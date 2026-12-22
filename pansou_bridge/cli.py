"""CLI entry point and command implementations."""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

import pansou_bridge as _pb

from .config import Config, _guess_type, normalize_url, redact_url
from .store import DedupStore

LOG = logging.getLogger("bridge")

def do_ping(cfg: Config) -> None:
    """Lightweight liveness check: dedup DB exists and is readable."""
    p = Path(cfg.db_path)
    if not p.is_file():
        raise RuntimeError(f"dedup DB not found: {p}")
    conn = sqlite3.connect(f"file:{p}?mode=ro", uri=True, timeout=10)
    try:
        conn.execute("SELECT 1").fetchone()
    finally:
        conn.close()
    print("PONG")


async def do_status(cfg: Config, show_url: bool = False) -> None:
    store = DedupStore(cfg.db_path)
    try:
        data = store.stats()
        p = Path(cfg.db_path)
        data["db_bytes"] = p.stat().st_size if p.exists() else 0
        data["retry_candidates"] = len(store.retry_candidates(
            cfg.max_attempts, cfg.pending_retry_hours,
            cfg.ack_failed_retry_hours))
        data["pending"] = store.list_status("pending")
        data["failed"] = store.list_status("failed")
        data["by_keyword"] = store.by_keyword()
        data["meta"] = {
            "last_round_at": store.get_meta("last_round_at") or "",
            "last_success_at": store.get_meta("last_success_at") or "",
        }
        if not show_url:
            for key in ("recent", "pending", "failed"):
                for row in data.get(key) or []:
                    if row.get("url"):
                        row["url"] = redact_url(row["url"])
        print(json.dumps(data, ensure_ascii=False, indent=2))
    finally:
        store.close()


async def do_send(cfg: Config, store: DedupStore, url: str,
                  password: str = "") -> None:
    """Manually send one link through the same claim/dedup pipeline."""
    link = {
        "url": normalize_url(url),
        "password": password,
        "type": _guess_type(url),
        "note": "",
    }
    chat = cfg.chat_for_type(link["type"])
    if not chat:
        raise ValueError("Missing required config: TARGET_CHAT/TARGET_CHATS")
    stats = {"sent": 0, "skipped": 0, "failed": 0, "searched": 0}
    tried: set[tuple[str, str]] = set()
    if cfg.dry_run:
        await _pb._deliver(cfg, store, None, link, chat, "manual",
                       False, stats, tried)
    else:
        cfg.validate_for_send()
        client = _pb.make_client(cfg)
        await client.connect()
        try:
            if not await client.is_user_authorized():
                raise RuntimeError("Telegram not authorized, run `login` first")
            await client.get_entity(chat)
            await _pb._deliver(cfg, store, client, link, chat, "manual",
                           False, stats, tried)
        finally:
            await client.disconnect()
    if stats["sent"]:
        print(f"sent: {link['url']}")
    elif stats["skipped"]:
        print(f"skipped (already sent): {link['url']}")
    else:
        raise RuntimeError(f"send failed: {link['url']}")


async def run(cfg: Config, command: str, extra: list[str] | None = None,
              show_url: bool = False) -> None:
    extra = extra or []
    if command == "sendcode":
        await _pb.do_send_code(cfg)
        return
    if command == "login":
        await _pb.do_login(cfg)
        return
    if command == "check":
        await _pb.do_check(cfg)
        return
    if command == "search":
        pansou = _pb.PansouClient(cfg)
        kws = cfg.keywords or [""]
        for kw in kws:
            links = await asyncio.to_thread(pansou.search, kw)
            print(json.dumps({"keyword": kw, "count": len(links), "links": links},
                             ensure_ascii=False, indent=2))
        return
    if command == "ping":
        do_ping(cfg)
        return
    if command == "status":
        if show_url:
            await _pb.do_status(cfg, show_url=True)
        else:
            await _pb.do_status(cfg)
        return

    store = DedupStore(cfg.db_path)
    try:
        if command == "send":
            if not extra:
                raise ValueError("usage: bridge.py send <url> [password]")
            await _pb.do_send(cfg, store, extra[0],
                          extra[1] if len(extra) > 1 else "")
            return
        if command == "vacuum":
            store.vacuum()
            print("vacuumed")
            return
        if command == "backup":
            if not extra:
                raise ValueError("usage: bridge.py backup <path>")
            store.backup(extra[0])
            print(f"backup written: {extra[0]}")
            return
        if not cfg.keywords:
            raise ValueError("KEYWORDS is required for once/daemon")
        if command == "once":
            stats = await _pb.run_round(cfg, store, cfg.keywords)
            LOG.info("round done: sent=%s skipped=%s failed=%s",
                     stats["sent"], stats["skipped"], stats["failed"])
            return
        await _pb.daemon(cfg, store)
    finally:
        store.close()


class _JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        data = {
            "ts": datetime.fromtimestamp(
                record.created, timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "msg": record.getMessage(),
        }
        if record.exc_info:
            data["exc"] = self.formatException(record.exc_info)
        return json.dumps(data, ensure_ascii=False)


def _setup_logging(cfg: Config) -> None:
    handler = logging.StreamHandler(sys.stderr)
    if cfg.log_format == "json":
        handler.setFormatter(_JsonFormatter())
    else:
        handler.setFormatter(
            logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
    logging.basicConfig(
        level=getattr(logging, cfg.log_level, logging.INFO),
        handlers=[handler],
        force=True,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "command",
        nargs="?",
        default="daemon",
        choices=["sendcode", "login", "check", "search", "once", "daemon",
                 "send", "status", "ping", "vacuum", "backup"],
    )
    parser.add_argument("extra", nargs="*",
                        help="extra args (send: <url> [password])")
    parser.add_argument("--show-url", action="store_true",
                        help="status: print full URLs instead of redacted")
    args = parser.parse_args()
    _pb.load_env_file()
    try:
        _pb.load_config_file()
        cfg = Config.from_env()
    except ValueError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 2
    _pb._setup_logging(cfg)
    try:
        cfg.validate()
        asyncio.run(_pb.run(cfg, args.command, args.extra,
                        show_url=args.show_url))
    except (ValueError, RuntimeError) as exc:
        LOG.error("%s", exc)
        return 2
    except KeyboardInterrupt:
        LOG.info("interrupted")
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
