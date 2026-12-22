"""Sending links, ack reconciliation and batch delivery."""
from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime, timezone
from typing import Any

import pansou_bridge as _pb

from .config import Config, build_command, normalize_url, title_key
from .metrics import _log_url, _metric_inc, _metric_inc_labeled
from .store import DedupStore, _now_iso
from .telegram import _is_auth_error, _is_flood_wait

LOG = logging.getLogger("bridge")

def _reply_to_id(msg: Any) -> int | None:
    rid = getattr(msg, "reply_to_msg_id", None)
    if rid is None:
        rt = getattr(msg, "reply_to", None)
        rid = getattr(rt, "reply_to_msg_id", None) if rt is not None else None
    return rid


_URL_RE = re.compile(r"https?://[^\s\"'<>]+")


async def reconcile_acks(client, cfg: Config, store: DedupStore) -> int:
    """Match bot replies to our sent links and update link states.

    A message matches when it replies to our message, or (fallback) when it
    quotes the same link URL or the same normalized title. Only messages
    younger than ACK_MAX_AGE_MINUTES are considered; the newest match wins.
    """
    if not cfg.ack_enabled:
        return 0
    now = datetime.now(timezone.utc)
    pending_rows = store.ack_pending(
        limit=cfg.ack_pending_limit,
        older_than_minutes=cfg.ack_max_age_minutes)
    if len(pending_rows) >= cfg.ack_pending_limit:
        LOG.warning(
            "ack window full (%s rows); older sent messages are not matched",
            cfg.ack_pending_limit)
    tracked: dict[tuple[str, int], dict[str, Any]] = {}
    by_url: dict[tuple[str, str], dict[str, Any]] = {}
    by_title: dict[tuple[str, str], dict[str, Any]] = {}
    for pending in pending_rows:
        last = pending.get("last_attempt_at")
        if last:
            try:
                age = (now - datetime.fromisoformat(last)).total_seconds()
            except ValueError:
                age = 0.0
            if age > cfg.ack_max_age_minutes * 60:
                continue
        tracked[(pending["chat_id"], pending["message_id"])] = pending
        by_url[(pending["chat_id"], normalize_url(pending["url"]))] = pending
        key = title_key(pending.get("note") or "")
        if key and len(key) >= cfg.ack_title_min_chars:
            by_title[(pending["chat_id"], key)] = pending
    if not tracked:
        return 0
    updated = 0
    handled: set[tuple[str, int]] = set()
    for chat in sorted({c for c, _ in tracked}):
        try:
            msgs = await client.get_messages(chat, limit=cfg.ack_lookback)
        except Exception as exc:
            LOG.warning("ack fetch failed for %s: %s", chat, exc)
            continue
        for msg in msgs or []:
            rid = _reply_to_id(msg)
            text = (getattr(msg, "message", None)
                    or getattr(msg, "text", None) or "")
            entry = tracked.get((chat, rid)) if rid is not None else None
            if entry is None:
                low = text.lower()
                for found in _URL_RE.findall(text):
                    entry = by_url.get((chat, normalize_url(found)))
                    if entry is not None:
                        break
                if entry is None and low and cfg.ack_title_fallback:
                    text_key = title_key(low) or ""
                    if text_key:
                        best: tuple[int, dict[str, Any]] | None = None
                        for (c, key), item in by_title.items():
                            if c == chat and key in text_key and (
                                    best is None or len(key) > best[0]):
                                best = (len(key), item)
                        if best is not None:
                            entry = best[1]
            if entry is None:
                continue
            eid = (entry["chat_id"], entry["message_id"])
            if eid in handled:
                continue
            low = text.lower()
            if any(w in low for w in cfg.ack_failure_words):
                store.mark_failed(entry["url"], chat)
                updated += 1
                handled.add(eid)
                _metric_inc("ack_failed_total")
                LOG.info("ack FAILED: %s", _log_url(cfg, entry["url"]))
            elif any(w in low for w in cfg.ack_success_words):
                store.mark_acked(entry["url"], chat)
                updated += 1
                handled.add(eid)
                _metric_inc("acked_total")
                LOG.info("ack OK: %s", _log_url(cfg, entry["url"]))
    return updated


async def _deliver(cfg: Config, store: DedupStore, client, link: dict[str, str],
                   chat: str, keyword: str, retry_enabled: bool,
                   stats: dict[str, int], tried: set[tuple[str, str]]) -> bool:
    """Send one link (or simulate in dry-run). Returns True if sent.

    ``tried`` records (url, chat) pairs already handled in this round so the
    second pass never re-counts a link that was skipped or failed.
    """
    url = link["url"]
    key = (normalize_url(url), chat)
    if key in tried:
        return False
    tried.add(key)
    text = build_command(cfg, link)

    if cfg.dry_run:
        skip, reason = store.should_skip(
            url, cfg.max_attempts, cfg.pending_retry_hours, chat,
            cfg.ack_failed_retry_hours)
        if skip:
            stats["skipped"] += 1
            _metric_inc("skipped_total")
            LOG.debug("skip (%s): %s", reason, _log_url(cfg, url))
            return False
        LOG.info("[DRY_RUN] would send: %s", text)
        stats["sent"] += 1
        _metric_inc("sent_total")
        return True

    claim = store.claim(
        url, keyword, chat, link, cfg.max_attempts, cfg.pending_retry_hours,
        dedup_by_title=cfg.dedup_by_title,
        failed_retry_hours=cfg.ack_failed_retry_hours,
    )
    if claim is None:
        stats["skipped"] += 1
        _metric_inc("skipped_total")
        LOG.debug("skip (already handled): %s", _log_url(cfg, url))
        return False

    async def _send() -> Any:
        return await client.send_message(chat, text)

    try:
        msg = await _send()
    except Exception as exc:
        if _is_flood_wait(exc):
            wait = int(getattr(exc, "seconds", 0) or 0)
            if wait <= cfg.flood_wait_max:
                LOG.warning("FloodWait %ss, sleeping then retrying once", wait)
                await asyncio.sleep(wait)
                try:
                    msg = await _send()
                except Exception as exc2:
                    store.abort(url, chat, claim.prev)
                    stats["failed"] += 1
                    _metric_inc("failed_total")
                    reason = "flood_wait" if _is_flood_wait(exc2) else "send_error"
                    _metric_inc_labeled(
                        "send_failures_total",
                        f'reason="{reason}"')
                    LOG.warning("send FAILED %s: %s", _log_url(cfg, url), exc2)
                    if _is_auth_error(exc2):
                        raise
                    return False
            else:
                store.defer(url, chat, claim.prev, wait)
                stats["failed"] += 1
                _metric_inc("failed_total")
                _metric_inc_labeled("send_failures_total",
                                    'reason="flood_wait"')
                LOG.warning(
                    "FloodWait %ss exceeds FLOOD_WAIT_MAX_SEC=%s; deferred "
                    "this link", wait, cfg.flood_wait_max)
                return False
        else:
            store.abort(url, chat, claim.prev)
            stats["failed"] += 1
            _metric_inc("failed_total")
            _metric_inc_labeled("send_failures_total", 'reason="send_error"')
            LOG.warning("send FAILED %s: %s", _log_url(cfg, url), exc)
            if _is_auth_error(exc):
                raise
            return False

    store.complete(
        url, chat, retry_enabled, cfg.max_attempts,
        message_id=getattr(msg, "id", None),
    )
    store.set_meta("last_success_at", _now_iso())
    stats["sent"] += 1
    _metric_inc("sent_total")
    LOG.info("sent: %s", _log_url(cfg, url))
    return True




async def _deliver_batch(cfg: Config, store: DedupStore, client,
                         items: list[tuple[dict[str, str], str, str]],
                         retry_enabled: bool, stats: dict[str, int],
                         tried: set[tuple[str, str]],
                         concurrency: int) -> int:
    """Deliver queued (link, chat, keyword) items; same-chat sends stay ordered."""
    if not items:
        return 0
    if concurrency <= 1:
        sent = 0
        for link, chat, kw in items:
            if await _pb._deliver(cfg, store, client, link, chat, kw,
                              retry_enabled, stats, tried):
                sent += 1
        return sent
    sem = asyncio.Semaphore(concurrency)
    locks: dict[str, asyncio.Lock] = {}

    async def one(link: dict[str, str], chat: str, kw: str) -> bool:
        async with sem:
            lock = locks.setdefault(chat, asyncio.Lock())
            async with lock:
                return await _pb._deliver(cfg, store, client, link, chat, kw,
                                      retry_enabled, stats, tried)

    results = await asyncio.gather(*(one(*item) for item in items))
    return sum(1 for r in results if r)


