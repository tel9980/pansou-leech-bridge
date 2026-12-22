#!/usr/bin/env python3
"""pansou -> mirror-leech-telegram-bot bridge.

Searches pansou's /api/search, extracts sharing links, and sends
"/mirror <url>" to a Telegram chat via a Telegram user session so that
mirror-leech-telegram-bot starts downloading/uploading.

Commands:
    sendcode  Send Telegram login code (fill the code into .env LOGIN_CODE)
    login     Complete login using LOGIN_CODE from .env, print TELETHON_SESSION
              (without LOGIN_CODE it falls back to interactive login)
    check     Validate config, ping pansou, verify Telegram access (no send)
    search    Only query pansou and print results (no Telegram needed)
    once      One search -> dedup -> send cycle, then exit
    daemon    Repeat `once` every INTERVAL_SEC seconds

All configuration comes from environment variables (see config.example.env).
The .env file is loaded automatically on startup.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import sqlite3
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urlparse

import requests

LOG = logging.getLogger("bridge")


# --------------------------------------------------------------------------- #
# config
# --------------------------------------------------------------------------- #
def _split(value: str | None) -> list[str]:
    if not value:
        return []
    return [part.strip() for part in value.split(",") if part.strip()]


def _bool(value: str | None, default: bool = False) -> bool:
    if value is None or value == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def load_env_file(path: str | None = None) -> None:
    """Load KEY=VALUE pairs from a .env file without overriding real env vars.

    Real environment variables (e.g. injected by Docker) take precedence.
    Supports inline comments after whitespace ``KEY=value # comment`` and
    quoted values. Missing file is a no-op.
    """
    target = Path(path or os.getenv("ENV_FILE", ".env"))
    if not target.is_file():
        return
    for raw in target.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        key, val = key.strip(), val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in ("'", '"'):
            val = val[1:-1]
        else:
            marker = val.find(" #")
            if marker != -1:
                val = val[:marker].rstrip()
        os.environ.setdefault(key, val)


def _parse_proxy(url: str | None) -> tuple[tuple | None, dict | None]:
    """Return (telethon_proxy_tuple, requests_proxies_dict)."""
    if not url:
        return None, None
    parsed = urlparse(url)
    if not parsed.scheme or not parsed.hostname:
        raise ValueError(f"Invalid PROXY: {url!r}")
    scheme = parsed.scheme.lower()
    host, port = parsed.hostname, parsed.port or {
        "http": 80, "https": 443, "socks5": 1080, "socks5h": 1080,
    }.get(scheme, 1080)
    scheme_for_telethon = "socks5" if scheme == "socks5h" else scheme
    telethon_proxy = (
        scheme_for_telethon, host, port,
        parsed.username or None, parsed.password or None,
    )
    return telethon_proxy, {"http": url, "https": url}


@dataclass
class Config:
    pansou_url: str = "http://127.0.0.1:8888"
    pansou_token: str = ""
    keywords: list[str] = field(default_factory=list)
    cloud_types: list[str] = field(default_factory=list)
    filter_include: list[str] = field(default_factory=list)
    filter_exclude: list[str] = field(default_factory=list)
    channels: list[str] = field(default_factory=list)
    plugins: list[str] = field(default_factory=list)
    src: str = "all"
    res: str = "merge"
    refresh: bool = False
    request_timeout: int = 60

    target_chat: str = ""
    bot_command: str = "/mirror"
    api_id: int = 0
    api_hash: str = ""
    phone: str = ""
    login_code: str = ""
    phone_hash: str = ""
    twofa_password: str = ""
    session_string: str = ""
    session_path: str = "./data/bridge"
    db_path: str = "./data/bridge.db"

    max_per_run: int = 10
    send_interval: float = 2.0
    interval: int = 3600
    dry_run: bool = False
    proxy_url: str = ""
    log_level: str = "INFO"

    telethon_proxy: tuple | None = None
    requests_proxies: dict | None = None

    @classmethod
    def from_env(cls) -> "Config":
        cfg = cls(
            pansou_url=os.getenv("PANSOU_URL", "http://127.0.0.1:8888").rstrip("/"),
            pansou_token=os.getenv("PANSOU_TOKEN", ""),
            keywords=_split(os.getenv("KEYWORDS")),
            cloud_types=_split(os.getenv("CLOUD_TYPES")),
            filter_include=_split(os.getenv("FILTER_INCLUDE")),
            filter_exclude=_split(os.getenv("FILTER_EXCLUDE")),
            channels=_split(os.getenv("CHANNELS")),
            plugins=_split(os.getenv("PLUGINS")),
            src=os.getenv("SRC", "all"),
            res=os.getenv("RES", "merge"),
            refresh=_bool(os.getenv("REFRESH")),
            request_timeout=int(os.getenv("REQUEST_TIMEOUT", "60")),
            target_chat=os.getenv("TARGET_CHAT", ""),
            bot_command=os.getenv("BOT_COMMAND", "/mirror"),
            api_id=int(os.getenv("API_ID", "0") or 0),
            api_hash=os.getenv("API_HASH", ""),
            phone=os.getenv("PHONE", ""),
            login_code=os.getenv("LOGIN_CODE", ""),
            phone_hash=os.getenv("PHONE_HASH", ""),
            twofa_password=os.getenv("TWOFA_PASSWORD", ""),
            session_string=os.getenv("TELETHON_SESSION", ""),
            session_path=os.getenv("SESSION_PATH", "./data/bridge"),
            db_path=os.getenv("DB_PATH", "./data/bridge.db"),
            max_per_run=int(os.getenv("MAX_PER_RUN", "10")),
            send_interval=float(os.getenv("SEND_INTERVAL_SEC", "2")),
            interval=int(os.getenv("INTERVAL_SEC", "3600")),
            dry_run=_bool(os.getenv("DRY_RUN")),
            proxy_url=os.getenv("PROXY", ""),
            log_level=os.getenv("LOG_LEVEL", "INFO").upper(),
        )
        cfg.telethon_proxy, cfg.requests_proxies = _parse_proxy(cfg.proxy_url)
        return cfg

    def validate_for_send(self) -> None:
        missing = []
        if not self.target_chat:
            missing.append("TARGET_CHAT")
        if not self.session_string and not (self.api_id and self.api_hash):
            missing.append("API_ID/API_HASH (or TELETHON_SESSION)")
        if missing:
            raise ValueError("Missing required config: " + ", ".join(missing))


# --------------------------------------------------------------------------- #
# pansou client
# --------------------------------------------------------------------------- #
class PansouClient:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.session = requests.Session()
        if cfg.requests_proxies:
            self.session.proxies.update(cfg.requests_proxies)
        if cfg.pansou_token:
            self.session.headers.update(
                {"Authorization": f"Bearer {cfg.pansou_token}"}
            )

    def health(self) -> dict:
        resp = self.session.get(
            f"{self.cfg.pansou_url}/api/health", timeout=self.cfg.request_timeout
        )
        resp.raise_for_status()
        return resp.json()

    def search(self, keyword: str) -> list[dict[str, str]]:
        payload: dict[str, Any] = {
            "kw": keyword,
            "res": self.cfg.res,
            "src": self.cfg.src,
            "refresh": self.cfg.refresh,
        }
        if self.cfg.channels:
            payload["channels"] = self.cfg.channels
        if self.cfg.plugins:
            payload["plugins"] = self.cfg.plugins
        if self.cfg.cloud_types:
            payload["cloud_types"] = self.cfg.cloud_types
        if self.cfg.filter_include or self.cfg.filter_exclude:
            payload["filter"] = {
                "include": self.cfg.filter_include,
                "exclude": self.cfg.filter_exclude,
            }
        resp = self.session.post(
            f"{self.cfg.pansou_url}/api/search",
            json=payload,
            timeout=self.cfg.request_timeout,
        )
        resp.raise_for_status()
        data = resp.json()

        links: list[dict[str, str]] = []
        for dtype, group in (data.get("merged_by_type") or {}).items():
            for item in group or []:
                if item.get("url"):
                    links.append({
                        "url": item["url"],
                        "password": item.get("password", ""),
                        "type": dtype,
                        "note": item.get("note", ""),
                    })
        for item in data.get("results") or []:
            for link in item.get("links") or []:
                if link.get("url"):
                    links.append({
                        "url": link["url"],
                        "password": link.get("password", ""),
                        "type": link.get("type", "unknown"),
                        "note": link.get("work_title", ""),
                    })
        return _dedupe(links)


def _dedupe(links: Iterable[dict[str, str]]) -> list[dict[str, str]]:
    seen: set[str] = set()
    out: list[dict[str, str]] = []
    for link in links:
        url = link["url"].strip()
        if url and url not in seen:
            seen.add(url)
            link["url"] = url
            out.append(link)
    return out


# --------------------------------------------------------------------------- #
# dedup store
# --------------------------------------------------------------------------- #
class DedupStore:
    def __init__(self, path: str):
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(p))
        self.conn.execute(
            """CREATE TABLE IF NOT EXISTS sent (
                   url TEXT PRIMARY KEY,
                   sent_at TEXT NOT NULL,
                   keyword TEXT,
                   chat_id TEXT
               )"""
        )
        self.conn.commit()

    def already_sent(self, url: str) -> bool:
        row = self.conn.execute(
            "SELECT 1 FROM sent WHERE url = ?", (url,)
        ).fetchone()
        return row is not None

    def mark(self, url: str, keyword: str, chat_id: str) -> None:
        self.conn.execute(
            "INSERT OR REPLACE INTO sent (url, sent_at, keyword, chat_id) "
            "VALUES (?, ?, ?, ?)",
            (url, datetime.now(timezone.utc).isoformat(), keyword, str(chat_id)),
        )
        self.conn.commit()

    def count(self) -> int:
        return self.conn.execute("SELECT COUNT(*) FROM sent").fetchone()[0]

    def close(self) -> None:
        self.conn.close()


# --------------------------------------------------------------------------- #
# telegram sender
# --------------------------------------------------------------------------- #
def _make_session(cfg: Config):
    from telethon.sessions import StringSession, SQLiteSession

    if cfg.session_string:
        return StringSession(cfg.session_string)
    Path(cfg.session_path + ".session").parent.mkdir(parents=True, exist_ok=True)
    return SQLiteSession(cfg.session_path)


def make_client(cfg: Config):
    from telethon import TelegramClient

    return TelegramClient(
        _make_session(cfg),
        cfg.api_id,
        cfg.api_hash,
        proxy=cfg.telethon_proxy,
    )


async def _login_finalize(client, cfg: Config) -> None:
    """Handle optional 2FA and print the reusable session string."""
    from telethon.errors import SessionPasswordNeededError

    try:
        me = await client.get_me()
    except SessionPasswordNeededError:
        if not cfg.twofa_password:
            raise RuntimeError(
                "2FA is enabled: fill TWOFA_PASSWORD in .env and run `login` again"
            )
        await client.sign_in(password=cfg.twofa_password)
        me = await client.get_me()
    if me is None:
        raise RuntimeError("Login failed: no user returned")
    print("\n=== LOGIN OK ===")
    print(f"User: {me.id} ({me.username or me.first_name})")
    print("LOGIN_CODE=  # clear the one-time code in .env")
    print("TELETHON_SESSION (copy this whole line into .env):")
    print(f"TELETHON_SESSION={client.session.save()}")
    print("=== END ===\n")


async def do_send_code(cfg: Config) -> None:
    """Step 1 of non-interactive login: request a Telegram login code."""
    if not (cfg.api_id and cfg.api_hash and cfg.phone):
        raise ValueError("sendcode requires API_ID, API_HASH and PHONE in .env")
    client = make_client(cfg)
    async with client:
        await client.connect()
        sent = await client.send_code_request(cfg.phone)
        LOG.info("Code sent to %s; fill LOGIN_CODE in .env, then run `login`",
                 cfg.phone)
        print(f"PHONE_HASH={sent.phone_hash}  # fill into .env PHONE_HASH")


async def do_login(cfg: Config) -> None:
    """Complete login using LOGIN_CODE from .env; interactive fallback."""
    from telethon.errors import SessionPasswordNeededError

    if not (cfg.api_id and cfg.api_hash):
        raise ValueError("login requires API_ID and API_HASH")
    client = make_client(cfg)
    async with client:
        if cfg.phone and cfg.login_code:
            # Non-interactive path: two steps via .env values.
            await client.connect()
            try:
                await client.sign_in(
                    phone=cfg.phone,
                    code=cfg.login_code,
                    phone_hash=cfg.phone_hash,
                )
            except SessionPasswordNeededError:
                if not cfg.twofa_password:
                    raise RuntimeError(
                        "2FA is enabled: fill TWOFA_PASSWORD in .env and run `login` again"
                    )
                await client.sign_in(password=cfg.twofa_password)
            await _login_finalize(client, cfg)
            return

        # Interactive fallback (for local terminal use only).
        await client.start(phone=cfg.phone or None)
        await _login_finalize(client, cfg)


async def do_check(cfg: Config) -> None:
    pansou = PansouClient(cfg)
    try:
        health = pansou.health()
        LOG.info("pansou OK: channels_count=%s plugins=%s",
                 health.get("channels_count"), health.get("plugin_count"))
    except Exception as exc:
        LOG.error("pansou check FAILED: %s", exc)
        raise
    if cfg.dry_run:
        LOG.info("DRY_RUN=1, skip Telegram check")
        return
    cfg.validate_for_send()
    client = make_client(cfg)
    async with client:
        await client.connect()
        if not await client.is_user_authorized():
            raise RuntimeError("Telegram not authorized, run `login` first")
        me = await client.get_me()
        entity = await client.get_entity(cfg.target_chat)
        LOG.info("Telegram OK: user=%s target=%s", me.id, entity.id)


async def send_links(cfg: Config, store: DedupStore, keyword: str,
                     links: list[dict[str, str]]) -> tuple[int, int, int]:
    """Return (sent, skipped, failed)."""
    sent = skipped = failed = 0
    client_ctx = None
    if not cfg.dry_run:
        cfg.validate_for_send()
        client_ctx = make_client(cfg)
        await client_ctx.connect()
        if not await client_ctx.is_user_authorized():
            raise RuntimeError("Telegram not authorized, run `login` first")
        await client_ctx.get_entity(cfg.target_chat)  # fail fast on bad chat

    try:
        for link in links:
            url = link["url"]
            if store.already_sent(url):
                skipped += 1
                LOG.debug("skip (already sent): %s", url)
                continue
            if sent >= cfg.max_per_run:
                LOG.info("hit MAX_PER_RUN=%s, stop", cfg.max_per_run)
                break
            text = f"{cfg.bot_command} {url}"
            if cfg.dry_run:
                LOG.info("[DRY_RUN] would send: %s", text)
                sent += 1
                continue
            try:
                await client_ctx.send_message(cfg.target_chat, text)
                store.mark(url, keyword, cfg.target_chat)
                sent += 1
                LOG.info("sent: %s", url)
                if cfg.send_interval > 0:
                    await asyncio.sleep(cfg.send_interval)
            except Exception as exc:
                failed += 1
                LOG.warning("send FAILED %s: %s", url, exc)
    finally:
        if client_ctx is not None:
            await client_ctx.disconnect()
    return sent, skipped, failed


async def run_cycle(cfg: Config, store: DedupStore, keyword: str) -> None:
    pansou = PansouClient(cfg)
    LOG.info("searching keyword=%r", keyword)
    links = pansou.search(keyword)
    LOG.info("got %s unique links", len(links))
    for link in links[:20]:
        LOG.debug("  [%s] %s %s", link["type"], link["url"], link["password"])
    sent, skipped, failed = await send_links(cfg, store, keyword, links)
    LOG.info("cycle done: sent=%s skipped=%s failed=%s", sent, skipped, failed)


async def run(cfg: Config, command: str) -> None:
    if command == "sendcode":
        await do_send_code(cfg)
        return
    if command == "login":
        await do_login(cfg)
        return
    if command == "check":
        await do_check(cfg)
        return
    if command == "search":
        pansou = PansouClient(cfg)
        kws = cfg.keywords or [""]
        for kw in kws:
            links = pansou.search(kw)
            print(json.dumps({"keyword": kw, "count": len(links), "links": links},
                             ensure_ascii=False, indent=2))
        return

    store = DedupStore(cfg.db_path)
    try:
        if not cfg.keywords:
            raise ValueError("KEYWORDS is required for once/daemon")
        if command == "once":
            for kw in cfg.keywords:
                await run_cycle(cfg, store, kw)
            return
        idx = 0
        LOG.info("daemon started: interval=%ss keywords=%s", cfg.interval, cfg.keywords)
        while True:
            kw = cfg.keywords[idx % len(cfg.keywords)]
            idx += 1
            try:
                await run_cycle(cfg, store, kw)
            except Exception as exc:
                LOG.exception("cycle error: %s", exc)
            await asyncio.sleep(cfg.interval)
    finally:
        store.close()


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "command",
        nargs="?",
        default="daemon",
        choices=["sendcode", "login", "check", "search", "once", "daemon"],
    )
    args = parser.parse_args()
    load_env_file()
    cfg = Config.from_env()
    logging.basicConfig(
        level=getattr(logging, cfg.log_level, logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
        stream=sys.stderr,
    )
    try:
        asyncio.run(run(cfg, args.command))
    except (ValueError, RuntimeError) as exc:
        LOG.error("%s", exc)
        return 2
    except KeyboardInterrupt:
        LOG.info("interrupted")
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
