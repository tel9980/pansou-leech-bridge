"""Round orchestration and one-shot send."""
from __future__ import annotations

import asyncio
import logging
import random
import time
from datetime import datetime, timezone

import pansou_bridge as _pb

from .config import Config
from .metrics import _log_url, _metric_inc
from .store import DedupStore, _InstanceLock, _now_iso

LOG = logging.getLogger("bridge")

def _keyword_due(store: DedupStore, cfg: Config, kw: str) -> bool:
    """True when a keyword may be searched again (interval + idle backoff)."""
    interval_min = cfg.keyword_search_interval_min
    if interval_min <= 0:
        return True
    raw = store.get_meta(f"kw_last:{kw}")
    if not raw:
        return True
    try:
        last = datetime.fromisoformat(raw)
    except ValueError:
        return True
    idle = store.get_meta_int(f"kw_idle:{kw}")
    interval = interval_min * 60 * min(2 ** idle, 8)
    return (datetime.now(timezone.utc) - last).total_seconds() >= interval


def _mark_keyword_searched(store: DedupStore, cfg: Config, kw: str,
                           new_found: bool) -> None:
    if cfg.keyword_search_interval_min <= 0:
        return
    store.set_meta(f"kw_last:{kw}", _now_iso())
    idle = store.get_meta_int(f"kw_idle:{kw}")
    if new_found:
        store.set_meta(f"kw_idle:{kw}", "0")
    else:
        store.set_meta(f"kw_idle:{kw}", str(min(idle + 1, 6)))




async def run_round(cfg: Config, store: DedupStore,
                    keywords: list[str], client=None,
                    cache: dict[str, tuple[float, list[dict[str, str]]]]
                    | None = None) -> dict[str, int]:
    """One round: due retries, then every due keyword with fair quotas.

    ``client`` may be a long-lived Telegram client owned by the daemon; when
    omitted (``once``), a client is created and closed for this round only.
    """
    stats = {"sent": 0, "skipped": 0, "failed": 0, "searched": 0,
             "search_failed": 0}
    retry_enabled = cfg.pending_retry_hours > 0
    lock = _InstanceLock(cfg.db_path)
    if not lock.acquire():
        LOG.info("another round is running (lock held), skip this round")
        stats["locked"] = 1
        return stats
    try:
        recovered = store.recover_stale(
            cfg.stale_sending_minutes, cfg.max_attempts, retry_enabled)
        if recovered:
            LOG.info("recovered %s stale 'sending' rows", recovered)

        pansou = _pb.PansouClient(cfg)
        client_ctx = client
        own_client = False
        if not cfg.dry_run:
            cfg.validate_for_send()
            if client_ctx is None:
                client_ctx = _pb.make_client(cfg)
                own_client = True
                await client_ctx.connect()
            if not await client_ctx.is_user_authorized():
                raise RuntimeError("Telegram not authorized, run `login` first")
            for chat in cfg.chats():
                await client_ctx.get_entity(chat)  # fail fast on bad chat
            if cfg.ack_enabled:
                try:
                    await _pb.reconcile_acks(client_ctx, cfg, store)
                except Exception as exc:
                    LOG.warning("ack reconcile failed: %s", exc)
        try:
            tried: set[tuple[str, str]] = set()

            async def _maybe_sleep() -> None:
                if cfg.dry_run:
                    return
                delay = cfg.send_interval
                if cfg.send_jitter_sec > 0:
                    delay += random.uniform(0, cfg.send_jitter_sec)
                if delay > 0:
                    await asyncio.sleep(delay)

            # 1) retry queue: links that dropped out of search results
            for item in store.due_retries(
                    cfg.max_attempts, cfg.pending_retry_hours,
                    cfg.ack_failed_retry_hours):
                if stats["sent"] >= cfg.max_per_run:
                    break
                link = {
                    "url": item["url"], "password": item["password"],
                    "type": item["type"], "note": item["note"],
                }
                chat = item["chat_id"] or cfg.chat_for_type(link["type"])
                if await _pb._deliver(cfg, store, client_ctx, link, chat,
                                  item["keyword"], retry_enabled, stats,
                                  tried):
                    await _maybe_sleep()

            # 2) search every due keyword, rotating the start for fairness
            kws = list(keywords)
            if kws:
                start = store.get_meta_int("keyword_rotation", 0) % len(kws)
                rotated = kws[start:] + kws[:start]
                store.set_meta("keyword_rotation", str((start + 1) % len(kws)))
            else:
                rotated = []
            quota = max(1, cfg.max_per_run // len(rotated)) if rotated else 0
            results: dict[str, list[dict[str, str]]] = {}
            for kw in rotated:
                if stats["sent"] >= cfg.max_per_run:
                    break
                if not _keyword_due(store, cfg, kw):
                    LOG.debug("keyword %r not due yet, skip", kw)
                    continue
                LOG.info("searching keyword=%r", kw)
                cached = cache.get(kw) if (
                    cache is not None and cfg.search_cache_minutes > 0
                ) else None
                if cached is not None and (
                        time.monotonic() - cached[0]
                        < cfg.search_cache_minutes * 60):
                    links = cached[1]
                    LOG.debug("keyword %r served from cache", kw)
                else:
                    started = time.perf_counter()
                    try:
                        links = await asyncio.to_thread(pansou.search, kw)
                    except Exception as exc:
                        stats["search_failed"] += 1
                        _metric_inc("search_failures_total")
                        LOG.warning("search FAILED keyword=%r: %s", kw, exc)
                        continue
                    _metric_inc("searches_total")
                    _metric_inc("search_duration_seconds_sum",
                                time.perf_counter() - started)
                    _metric_inc("search_duration_seconds_count")
                    if cache is not None and cfg.search_cache_minutes > 0:
                        cache[kw] = (time.monotonic(), links)
                results[kw] = links
                stats["searched"] += len(links)
                _metric_inc("searched_total", len(links))
                if links:
                    store.set_meta(f"kw_empty:{kw}", "0")
                else:
                    store.set_meta(
                        f"kw_empty:{kw}",
                        str(store.get_meta_int(f"kw_empty:{kw}") + 1))
                LOG.info("got %s unique links", len(links))
                for link in links[:20]:
                    LOG.debug("  [%s] %s %s", link["type"],
                              _log_url(cfg, link["url"]), link["password"])
                before_sent = stats["sent"]
                batch: list[tuple[dict[str, str], str, str]] = []
                for link in links:
                    if stats["sent"] >= cfg.max_per_run or len(batch) >= quota:
                        break
                    chat = cfg.chat_for_type(link["type"])
                    batch.append((link, chat, kw))
                sent_now = await _pb._deliver_batch(
                    cfg, store, client_ctx, batch, retry_enabled, stats,
                    tried, cfg.send_concurrency)
                for _ in range(sent_now):
                    await _maybe_sleep()
                _mark_keyword_searched(store, cfg, kw,
                                       new_found=stats["sent"] > before_sent)

            # 3) leftover budget: second pass over already-fetched results
            if stats["sent"] < cfg.max_per_run:
                for kw in rotated:
                    if stats["sent"] >= cfg.max_per_run:
                        break
                    for link in results.get(kw, []):
                        if stats["sent"] >= cfg.max_per_run:
                            break
                        chat = cfg.chat_for_type(link["type"])
                        if await _pb._deliver(cfg, store, client_ctx, link, chat,
                                          kw, retry_enabled, stats, tried):
                            await _maybe_sleep()
            if stats["sent"] >= cfg.max_per_run:
                LOG.info("hit MAX_PER_RUN=%s, stop", cfg.max_per_run)
        finally:
            if own_client and client_ctx is not None:
                await client_ctx.disconnect()
    finally:
        lock.release()
    return stats


