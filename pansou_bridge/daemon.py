"""Daemon loop."""
from __future__ import annotations

import asyncio
import contextlib
import logging
import signal
import time
from pathlib import Path

import pansou_bridge as _pb

from .config import Config
from .metrics import _metric_inc
from .store import DedupStore, _now_iso
from .telegram import _is_auth_error

LOG = logging.getLogger("bridge")

async def daemon(cfg: Config, store: DedupStore) -> None:
    stop = asyncio.Event()
    try:
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(sig, stop.set)
    except (NotImplementedError, RuntimeError):  # pragma: no cover
        pass

    client = None
    if not cfg.dry_run:
        cfg.validate_for_send()
        client = _pb.make_client(cfg)
        try:
            await client.connect()
            if not await client.is_user_authorized():
                await _pb.send_alert(
                    cfg,
                    "pansou-leech-bridge: Telegram 会话未授权/已失效，"
                    "请重新运行 login")
                raise RuntimeError(
                    "Telegram not authorized, run `login` first")
            for chat in cfg.chats():
                await client.get_entity(chat)
        except Exception:
            with contextlib.suppress(Exception):
                await client.disconnect()
            raise

    metrics_task = None
    if cfg.metrics_port > 0:
        metrics_task = asyncio.create_task(_pb._metrics_server(cfg, store, stop))
        LOG.info("metrics endpoint on http://%s:%s/metrics",
                 cfg.metrics_host, cfg.metrics_port)

    cache: dict[str, tuple[float, list[dict[str, str]]]] = {}
    consecutive_failed = 0
    alerting = False
    last_alert = 0.0
    db_alert_at = 0.0
    empty_alerted: set[str] = set()
    LOG.info("daemon started: interval=%ss keywords=%s", cfg.interval,
             cfg.keywords)
    if cfg.alert_on_start:
        await _pb.send_alert(
            cfg,
            f"pansou-leech-bridge: 已启动 (keywords={len(cfg.keywords)}, "
            f"interval={cfg.interval}s)", client=client)
    try:
        while not stop.is_set():
            failed_round = 0
            started = time.perf_counter()
            try:
                if client is not None and not client.is_connected():
                    await client.connect()
                stats = await _pb.run_round(cfg, store, cfg.keywords,
                                        client=client, cache=cache)
                _metric_inc("rounds_total")
                _metric_inc("round_duration_seconds_sum",
                            time.perf_counter() - started)
                _metric_inc("round_duration_seconds_count")
                store.set_meta("last_round_at", _now_iso())
                LOG.info("round done: sent=%s skipped=%s failed=%s",
                         stats["sent"], stats["skipped"], stats["failed"])
                if stats["failed"] > 0:
                    failed_round = 1
                if cfg.alert_empty_rounds > 0:
                    for kw in cfg.keywords:
                        n = store.get_meta_int(f"kw_empty:{kw}")
                        if n >= cfg.alert_empty_rounds and kw not in empty_alerted:
                            empty_alerted.add(kw)
                            await _pb.send_alert(
                                cfg,
                                f"pansou-leech-bridge: 关键词 {kw!r} 连续 "
                                f"{n} 轮没有结果", client=client)
                        elif n == 0:
                            empty_alerted.discard(kw)
            except Exception as exc:
                LOG.exception("round error: %s", exc)
                failed_round = 1
                _metric_inc("rounds_failed_total")
                if _is_auth_error(exc):
                    await _pb.send_alert(
                        cfg,
                        "pansou-leech-bridge: Telegram 会话失效"
                        f"（{type(exc).__name__}），请重新运行 login",
                        client=None)
                    raise RuntimeError(
                        "Telegram session invalid, run `login` again") from exc

            if cfg.dedup_ttl_days > 0:
                try:
                    removed = store.purge_older_than(cfg.dedup_ttl_days)
                    if removed:
                        LOG.info("purged %s old dedup rows", removed)
                        if cfg.db_vacuum_on_purge:
                            store.vacuum()
                except Exception as exc:
                    LOG.warning("purge failed: %s", exc)

            if cfg.alert_db_size_mb > 0:
                try:
                    size_mb = Path(cfg.db_path).stat().st_size / 1048576
                except OSError:
                    size_mb = 0.0
                now = time.monotonic()
                db_cooldown = cfg.alert_cooldown_minutes * 60 or 3600
                if size_mb >= cfg.alert_db_size_mb and (
                        db_alert_at == 0.0 or now - db_alert_at >= db_cooldown):
                    db_alert_at = now
                    await _pb.send_alert(
                        cfg,
                        f"pansou-leech-bridge: 去重库已 {size_mb:.1f} MB"
                        f" (阈值 {cfg.alert_db_size_mb} MB)", client=client)

            if cfg.alert_after_failed_rounds > 0:
                if failed_round:
                    consecutive_failed += 1
                else:
                    if alerting:
                        await _pb.send_alert(
                            cfg,
                            "pansou-leech-bridge: 已恢复，发送恢复正常",
                            client=client)
                        alerting = False
                    consecutive_failed = 0
                if consecutive_failed >= cfg.alert_after_failed_rounds:
                    now = time.monotonic()
                    cooldown = cfg.alert_cooldown_minutes * 60
                    if last_alert == 0.0 or now - last_alert >= cooldown:
                        await _pb.send_alert(
                            cfg,
                            f"pansou-leech-bridge: {consecutive_failed} "
                            "轮连续发送失败，请检查容器日志",
                            client=client)
                        last_alert = now
                        alerting = True
                    consecutive_failed = 0

            try:
                await asyncio.wait_for(stop.wait(), timeout=cfg.interval)
            except TimeoutError:
                pass
    finally:
        if metrics_task is not None:
            metrics_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await metrics_task
        if client is not None:
            try:
                await client.disconnect()
            except Exception:
                pass
    LOG.info("daemon stopping")


