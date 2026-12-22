"""Prometheus metrics rendering and the /metrics HTTP server."""
from __future__ import annotations

import asyncio
import contextlib
import logging
from datetime import datetime

from .config import Config, redact_url
from .store import DedupStore

LOG = logging.getLogger("bridge")

# --------------------------------------------------------------------------- #
# metrics
# --------------------------------------------------------------------------- #
_METRICS: dict[str, float] = {
    "sent_total": 0,
    "skipped_total": 0,
    "failed_total": 0,
    "searched_total": 0,
    "searches_total": 0,
    "search_failures_total": 0,
    "acked_total": 0,
    "ack_failed_total": 0,
    "rounds_total": 0,
    "rounds_failed_total": 0,
    "round_duration_seconds_sum": 0.0,
    "round_duration_seconds_count": 0,
    "search_duration_seconds_sum": 0.0,
    "search_duration_seconds_count": 0,
}

_METRICS_LABELED: dict[tuple[str, str], float] = {}

_METRIC_HELP: dict[str, str] = {
    "sent_total": "Links sent successfully",
    "skipped_total": "Links skipped by dedup",
    "failed_total": "Send failures",
    "searched_total": "Links returned by pansou",
    "searches_total": "pansou searches performed",
    "search_failures_total": "pansou searches that raised",
    "acked_total": "Bot acknowledgements (success)",
    "ack_failed_total": "Bot acknowledgements (failure)",
    "rounds_total": "Rounds executed",
    "rounds_failed_total": "Rounds that raised",
    "send_failures_total": "Send failures by reason",
}


def _metric_inc(name: str, value: float = 1) -> None:
    _METRICS[name] = _METRICS.get(name, 0) + value


def _metric_inc_labeled(name: str, label: str, value: float = 1) -> None:
    key = (name, label)
    _METRICS_LABELED[key] = _METRICS_LABELED.get(key, 0) + value


def _log_url(cfg: Config, url: str) -> str:
    return redact_url(url) if cfg.log_redact_urls else url


def render_metrics(cfg: Config, store: DedupStore) -> str:
    stats = store.stats(limit=0)
    retry = len(store.due_retries(
        cfg.max_attempts, cfg.pending_retry_hours, cfg.ack_failed_retry_hours))
    lines: list[str] = []
    for name in ("sent_total", "skipped_total", "failed_total",
                 "searched_total", "searches_total", "search_failures_total",
                 "acked_total", "ack_failed_total",
                 "rounds_total", "rounds_failed_total"):
        lines += [
            f"# HELP pansou_bridge_{name} {_METRIC_HELP[name]}",
            f"# TYPE pansou_bridge_{name} counter",
            f"pansou_bridge_{name} {_METRICS.get(name, 0)}",
        ]
    emitted: set[str] = set()
    for (name, label), value in sorted(_METRICS_LABELED.items()):
        if name not in emitted:
            lines += [
                f"# HELP pansou_bridge_{name} "
                f"{_METRIC_HELP.get(name, name)}",
                f"# TYPE pansou_bridge_{name} counter",
            ]
            emitted.add(name)
        lines.append(f"pansou_bridge_{name}{{{label}}} {value}")
    lines += [
        "# HELP pansou_bridge_round_duration_seconds Round wall time",
        "# TYPE pansou_bridge_round_duration_seconds summary",
        "pansou_bridge_round_duration_seconds_sum "
        f"{_METRICS['round_duration_seconds_sum']}",
        "pansou_bridge_round_duration_seconds_count "
        f"{_METRICS['round_duration_seconds_count']}",
        "# HELP pansou_bridge_search_duration_seconds pansou search time",
        "# TYPE pansou_bridge_search_duration_seconds summary",
        "pansou_bridge_search_duration_seconds_sum "
        f"{_METRICS['search_duration_seconds_sum']}",
        "pansou_bridge_search_duration_seconds_count "
        f"{_METRICS['search_duration_seconds_count']}",
    ]
    last = store.get_meta("last_success_at")
    last_ts = 0.0
    if last:
        try:
            last_ts = datetime.fromisoformat(last).timestamp()
        except ValueError:
            last_ts = 0.0
    lines += [
        "# HELP pansou_bridge_last_success_timestamp_seconds "
        "Unix time of the last successful send",
        "# TYPE pansou_bridge_last_success_timestamp_seconds gauge",
        f"pansou_bridge_last_success_timestamp_seconds {last_ts}",
        "# HELP pansou_bridge_up 1 while the daemon is serving metrics",
        "# TYPE pansou_bridge_up gauge",
        "pansou_bridge_up 1",
        "# HELP pansou_bridge_dedup_rows Dedup rows by status",
        "# TYPE pansou_bridge_dedup_rows gauge",
    ]
    for status, n in sorted(stats["by_status"].items()):
        lines.append(f'pansou_bridge_dedup_rows{{status="{status}"}} {n}')
    lines += [
        "# HELP pansou_bridge_dedup_rows_total Dedup rows total",
        "# TYPE pansou_bridge_dedup_rows_total gauge",
        f"pansou_bridge_dedup_rows_total {stats['total']}",
        "# HELP pansou_bridge_retry_queue Rows due for retry",
        "# TYPE pansou_bridge_retry_queue gauge",
        f"pansou_bridge_retry_queue {retry}",
    ]
    return "\n".join(lines) + "\n"


def _metrics_handler(cfg: Config, store: DedupStore):
    """Build the asyncio handler serving /metrics and /healthz."""

    async def handle(reader: asyncio.StreamReader,
                     writer: asyncio.StreamWriter) -> None:
        try:
            line = await asyncio.wait_for(reader.readline(), timeout=5)
            parts = line.decode("latin-1").split(" ")
            path = parts[1] if len(parts) > 1 else "/"
            headers: dict[str, str] = {}
            for _ in range(50):
                hline = await asyncio.wait_for(reader.readline(), timeout=5)
                if not hline or hline in (b"\r\n", b"\n"):
                    break
                key, _, val = hline.decode("latin-1").partition(":")
                headers[key.strip().lower()] = val.strip()
            if cfg.metrics_token and headers.get(
                    "authorization", "") != f"Bearer {cfg.metrics_token}":
                body = b"unauthorized\n"
                status = "401 Unauthorized"
            elif path == "/metrics":
                body = render_metrics(cfg, store).encode("utf-8")
                status = "200 OK"
            elif path == "/healthz":
                try:
                    store.conn.execute("SELECT 1").fetchone()
                    body = b"ok\n"
                    status = "200 OK"
                except Exception:
                    body = b"db error\n"
                    status = "503 Service Unavailable"
            else:
                body = b"not found\n"
                status = "404 Not Found"
            head = (
                f"HTTP/1.1 {status}\r\n"
                "Content-Type: text/plain; version=0.0.4; charset=utf-8\r\n"
                f"Content-Length: {len(body)}\r\n"
                "Connection: close\r\n\r\n"
            )
            writer.write(head.encode("latin-1") + body)
            await writer.drain()
        except Exception:  # a broken probe must never kill the server
            pass
        finally:
            with contextlib.suppress(Exception):
                writer.close()

    return handle


async def _metrics_server(cfg: Config, store: DedupStore,
                          stop: asyncio.Event) -> None:
    server = await asyncio.start_server(
        _metrics_handler(cfg, store), cfg.metrics_host, cfg.metrics_port)
    try:
        async with server:
            await stop.wait()
    finally:
        server.close()


