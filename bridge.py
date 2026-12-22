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
    once      One round: due retries + all keywords, then exit
    daemon    Repeat `once` every INTERVAL_SEC seconds (graceful on SIGTERM)
    send      Manually send one link: `send <url> [password]`
    status    Print dedup store statistics (no network)
    ping      Lightweight liveness check (dedup DB readable); for healthcheck

All configuration comes from environment variables (see config.example.env).
The .env file is loaded automatically on startup. Secret values can also be
supplied via <NAME>_FILE (Docker secrets).
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import json
import logging
import os
import re
import signal
import sqlite3
import sys
import time
import tomllib
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import requests

LOG = logging.getLogger("bridge")

# Secrets that may be provided as <NAME>_FILE (Docker secrets / K8s mounts).
SECRET_ENV_VARS = (
    "PANSOU_TOKEN",
    "API_HASH",
    "PHONE",
    "LOGIN_CODE",
    "PHONE_HASH",
    "TWOFA_PASSWORD",
    "TELETHON_SESSION",
)

# Query parameters that are tracking noise and safe to drop when normalizing.
_TRACKING_PARAMS = {
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content",
    "from", "spm", "share_source", "share_token", "source", "ref",
}

_DEFAULT_ACK_SUCCESS = [
    "任务已加入队列", "开始下载", "已完成", "上传成功", "保存成功",
    "queued", "started", "completed", "success",
]
_DEFAULT_ACK_FAILURE = ["失败", "错误", "error", "failed"]

# Optional config.toml values (env vars always win). Keys use env var names.
_FILE_CONFIG: dict[str, Any] = {}

# Edition/quality tokens stripped before title comparison, so "4K 中字" and
# "1080p 双语" of the same release collapse to the same title key.
_QUALITY_TOKENS = re.compile(
    r"(?:2160p|1080p|720p|480p|4k|8k|bluray|blu-ray|web-?dl|webrip|hdrip|"
    r"hdtv|bdrip|remux|x264|x265|h\.?264|h\.?265|hevc|aac|dts|hdr10?|"
    r"10bit|60fps|中文字幕|中字|双语|国语|粤语|字幕|完整版|未删减|高清|超清|蓝光|"
    r"无水印|无广告|原盘)",
    re.IGNORECASE,
)


# --------------------------------------------------------------------------- #
# small helpers
# --------------------------------------------------------------------------- #
def _split(value: str | None) -> list[str]:
    if not value:
        return []
    return [part.strip() for part in value.split(",") if part.strip()]


def _bool(value: str | None, default: bool = False) -> bool:
    if value is None or value == "":
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


def load_config_file(path: str | None = None) -> None:
    """Load optional config.toml; its keys are env var names (env wins)."""
    target = Path(path or os.getenv("CONFIG_FILE", "config.toml"))
    if not target.is_file():
        return
    try:
        data = tomllib.loads(target.read_text(encoding="utf-8"))
    except tomllib.TOMLDecodeError as exc:
        raise ValueError(f"Invalid config file {target}: {exc}") from None
    _FILE_CONFIG.update(data)


def _value(name: str) -> str | None:
    """Env var first, then config.toml value, normalized to a string."""
    raw = os.getenv(name)
    if raw is not None:
        return raw
    val = _FILE_CONFIG.get(name)
    if val is None:
        return None
    if isinstance(val, (list, tuple)):
        return ",".join(str(x) for x in val)
    if isinstance(val, dict):
        return ",".join(f"{k}:{v}" for k, v in val.items())
    if isinstance(val, bool):
        return "true" if val else "false"
    return str(val)


def _env(name: str, default: str = "") -> str:
    """Read NAME, or NAME_FILE (Docker secrets) when the file variant is set."""
    file_path = os.getenv(f"{name}_FILE")
    if file_path:
        p = Path(file_path)
        if not p.is_file():
            raise ValueError(f"{name}_FILE points to a missing file: {file_path}")
        return p.read_text(encoding="utf-8").strip()
    value = _value(name)
    return default if value is None else value


def _env_int(name: str, default: int) -> int:
    raw = _value(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return int(raw.strip())
    except ValueError:
        raise ValueError(f"{name} must be an integer, got {raw!r}") from None


def _env_float(name: str, default: float) -> float:
    raw = _value(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return float(raw.strip())
    except ValueError:
        raise ValueError(f"{name} must be a number, got {raw!r}") from None


def redact_url(url: str) -> str:
    """Shorten a share URL for logs: keep host, hide path/query tokens."""
    raw = (url or "").strip()
    try:
        p = urlparse(raw)
    except ValueError:
        return "***"
    if not p.scheme or not p.netloc:
        return "***"
    digest = hashlib.sha1(raw.encode("utf-8")).hexdigest()[:6]
    return f"{p.netloc}{p.path[:4]}\u2026{digest}"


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


def normalize_url(url: str) -> str:
    """Lower-case scheme/host, drop tracking query params and trailing slash."""
    raw = (url or "").strip()
    try:
        p = urlparse(raw)
    except ValueError:
        return raw
    if not p.scheme or not p.netloc:
        return raw
    query = [
        (k, v) for k, v in parse_qsl(p.query, keep_blank_values=True)
        if k.lower() not in _TRACKING_PARAMS
    ]
    path = p.path.rstrip("/") or ""
    return urlunparse((
        p.scheme.lower(), p.netloc.lower(), path, p.params,
        urlencode(query), p.fragment,
    ))


def title_key(note: str) -> str | None:
    """Normalized title for cross-netdisk dedup (quality tokens stripped)."""
    if not note:
        return None
    cleaned = _QUALITY_TOKENS.sub("", note.lower())
    key = re.sub(r"[\W_]+", "", cleaned, flags=re.UNICODE)
    return key or None


def _guess_type(url: str) -> str:
    host = urlparse(url).netloc.lower()
    table = {
        "pan.baidu.com": "baidu", "yun.baidu.com": "baidu",
        "pan.quark.cn": "quark",
        "pan.aliyun.com": "aliyun", "www.aliyundrive.com": "aliyun",
        "aliyundrive.com": "aliyun", "www.alipan.com": "aliyun",
        "alipan.com": "aliyun",
        "115.com": "115", "115cdn.com": "115",
        "cloud.189.cn": "tianyi", "caiyun.139.com": "mobile",
        "pan.xunlei.com": "xunlei",
    }
    for suffix, kind in table.items():
        if host == suffix or host.endswith("." + suffix):
            return kind
    return "unknown"


def _parse_route_map(value: str | None) -> dict[str, str]:
    """Parse ``quark:-100123,baidu:-100456`` into a dict."""
    out: dict[str, str] = {}
    for item in _split(value):
        if ":" not in item:
            raise ValueError(
                f"Invalid ROUTE_BY_TYPE entry {item!r}; expected type:chat_id"
            )
        kind, _, chat = item.partition(":")
        kind, chat = kind.strip(), chat.strip()
        if not kind or not chat:
            raise ValueError(
                f"Invalid ROUTE_BY_TYPE entry {item!r}; expected type:chat_id"
            )
        out[kind] = chat
    return out


# --------------------------------------------------------------------------- #
# metrics
# --------------------------------------------------------------------------- #
_METRICS: dict[str, int] = {
    "sent_total": 0,
    "skipped_total": 0,
    "failed_total": 0,
    "searched_total": 0,
    "acked_total": 0,
    "ack_failed_total": 0,
    "rounds_total": 0,
    "rounds_failed_total": 0,
}


def _metric_inc(name: str, value: int = 1) -> None:
    _METRICS[name] = _METRICS.get(name, 0) + value


def _log_url(cfg: Config, url: str) -> str:
    return redact_url(url) if cfg.log_redact_urls else url


def render_metrics(cfg: Config, store: DedupStore) -> str:
    stats = store.stats(limit=0)
    retry = len(store.due_retries(
        cfg.max_attempts, cfg.pending_retry_hours, cfg.ack_failed_retry_hours))
    lines = [
        "# HELP pansou_bridge_sent_total Links sent successfully",
        "# TYPE pansou_bridge_sent_total counter",
        f"pansou_bridge_sent_total {_METRICS['sent_total']}",
        "# HELP pansou_bridge_skipped_total Links skipped by dedup",
        "# TYPE pansou_bridge_skipped_total counter",
        f"pansou_bridge_skipped_total {_METRICS['skipped_total']}",
        "# HELP pansou_bridge_failed_total Send failures",
        "# TYPE pansou_bridge_failed_total counter",
        f"pansou_bridge_failed_total {_METRICS['failed_total']}",
        "# HELP pansou_bridge_searched_total Links returned by pansou",
        "# TYPE pansou_bridge_searched_total counter",
        f"pansou_bridge_searched_total {_METRICS['searched_total']}",
        "# HELP pansou_bridge_acked_total Bot acknowledgements (success)",
        "# TYPE pansou_bridge_acked_total counter",
        f"pansou_bridge_acked_total {_METRICS['acked_total']}",
        "# HELP pansou_bridge_ack_failed_total Bot acknowledgements (failure)",
        "# TYPE pansou_bridge_ack_failed_total counter",
        f"pansou_bridge_ack_failed_total {_METRICS['ack_failed_total']}",
        "# HELP pansou_bridge_rounds_total Rounds executed",
        "# TYPE pansou_bridge_rounds_total counter",
        f"pansou_bridge_rounds_total {_METRICS['rounds_total']}",
        "# HELP pansou_bridge_rounds_failed_total Rounds that raised",
        "# TYPE pansou_bridge_rounds_failed_total counter",
        f"pansou_bridge_rounds_failed_total {_METRICS['rounds_failed_total']}",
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
            if path == "/metrics":
                body = render_metrics(cfg, store).encode("utf-8")
                status = "200 OK"
            elif path == "/healthz":
                body = b"ok\n"
                status = "200 OK"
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


# --------------------------------------------------------------------------- #
# config
# --------------------------------------------------------------------------- #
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
    pansou_retries: int = 3

    target_chat: str = ""
    target_chats: list[str] = field(default_factory=list)
    route_by_type: dict[str, str] = field(default_factory=dict)
    bot_command: str = "/mirror"
    bot_command_template: str = ""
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
    log_format: str = "text"

    # dedup state machine
    pending_retry_hours: float = 0.0   # 0 = never auto-retry
    max_attempts: int = 3
    dedup_ttl_days: int = 0            # 0 = never purge
    dedup_by_title: bool = False
    stale_sending_minutes: int = 30

    # bot acknowledgement tracking
    ack_enabled: bool = False
    ack_success_words: list[str] = field(
        default_factory=lambda: list(_DEFAULT_ACK_SUCCESS))
    ack_failure_words: list[str] = field(
        default_factory=lambda: list(_DEFAULT_ACK_FAILURE))
    ack_max_age_minutes: int = 120
    ack_lookback: int = 100

    # flood wait
    flood_wait_max: int = 300

    # alerting
    alert_after_failed_rounds: int = 3  # 0 = disabled
    alert_cooldown_minutes: int = 60    # 0 = no cooldown
    log_redact_urls: bool = True

    # keyword scheduling (0 = search every round)
    keyword_search_interval_min: float = 0.0

    # bot-reported failures may be retried after this many hours (0 = never)
    ack_failed_retry_hours: float = 0.0

    # Prometheus metrics endpoint (0 = disabled)
    metrics_port: int = 0
    metrics_host: str = "127.0.0.1"

    telethon_proxy: tuple | None = None
    requests_proxies: dict | None = None

    @classmethod
    def from_env(cls) -> "Config":
        target_chat = (_value("TARGET_CHAT") or "").strip()
        target_chats = _split(_value("TARGET_CHATS"))
        if not target_chats and target_chat:
            target_chats = [target_chat]
        cfg = cls(
            pansou_url=(_value("PANSOU_URL") or "http://127.0.0.1:8888").rstrip("/"),
            pansou_token=_env("PANSOU_TOKEN"),
            keywords=_split(_value("KEYWORDS")),
            cloud_types=_split(_value("CLOUD_TYPES")),
            filter_include=_split(_value("FILTER_INCLUDE")),
            filter_exclude=_split(_value("FILTER_EXCLUDE")),
            channels=_split(_value("CHANNELS")),
            plugins=_split(_value("PLUGINS")),
            src=_value("SRC") or "all",
            res=_value("RES") or "merge",
            refresh=_bool(_value("REFRESH")),
            request_timeout=_env_int("REQUEST_TIMEOUT", 60),
            pansou_retries=_env_int("PANSOU_RETRIES", 3),
            target_chat=target_chat,
            target_chats=target_chats,
            route_by_type=_parse_route_map(_value("ROUTE_BY_TYPE")),
            bot_command=_value("BOT_COMMAND") or "/mirror",
            bot_command_template=_value("BOT_COMMAND_TEMPLATE") or "",
            api_id=_env_int("API_ID", 0),
            api_hash=_env("API_HASH"),
            phone=_env("PHONE"),
            login_code=_env("LOGIN_CODE"),
            phone_hash=_env("PHONE_HASH"),
            twofa_password=_env("TWOFA_PASSWORD"),
            session_string=_env("TELETHON_SESSION"),
            session_path=_value("SESSION_PATH") or "./data/bridge",
            db_path=_value("DB_PATH") or "./data/bridge.db",
            max_per_run=_env_int("MAX_PER_RUN", 10),
            send_interval=_env_float("SEND_INTERVAL_SEC", 2.0),
            interval=_env_int("INTERVAL_SEC", 3600),
            dry_run=_bool(_value("DRY_RUN")),
            proxy_url=_value("PROXY") or "",
            log_level=(_value("LOG_LEVEL") or "INFO").upper(),
            log_format=(_value("LOG_FORMAT") or "text").strip().lower(),
            pending_retry_hours=_env_float("PENDING_RETRY_HOURS", 0.0),
            max_attempts=_env_int("MAX_ATTEMPTS", 3),
            dedup_ttl_days=_env_int("DEDUP_TTL_DAYS", 0),
            dedup_by_title=_bool(_value("DEDUP_BY_TITLE")),
            stale_sending_minutes=_env_int("STALE_SENDING_MINUTES", 30),
            ack_enabled=_bool(_value("ACK_ENABLED")),
            ack_success_words=_split(_value("ACK_SUCCESS_WORDS"))
            or list(_DEFAULT_ACK_SUCCESS),
            ack_failure_words=_split(_value("ACK_FAILURE_WORDS"))
            or list(_DEFAULT_ACK_FAILURE),
            ack_max_age_minutes=_env_int("ACK_MAX_AGE_MINUTES", 120),
            ack_lookback=_env_int("ACK_LOOKBACK", 100),
            ack_failed_retry_hours=_env_float("ACK_FAILED_RETRY_HOURS", 0.0),
            flood_wait_max=_env_int("FLOOD_WAIT_MAX_SEC", 300),
            alert_after_failed_rounds=_env_int("ALERT_AFTER_FAILED_ROUNDS", 3),
            alert_cooldown_minutes=_env_int("ALERT_COOLDOWN_MINUTES", 60),
            log_redact_urls=_bool(_value("LOG_REDACT_URLS"), True),
            keyword_search_interval_min=_env_float(
                "KEYWORD_SEARCH_INTERVAL_MIN", 0.0),
            metrics_port=_env_int("METRICS_PORT", 0),
            metrics_host=_value("METRICS_HOST") or "127.0.0.1",
        )
        cfg.telethon_proxy, cfg.requests_proxies = _parse_proxy(cfg.proxy_url)
        return cfg

    def chats(self) -> list[str]:
        if self.target_chats:
            return [c for c in self.target_chats if c]
        return [self.target_chat] if self.target_chat else []

    def chat_for_type(self, kind: str) -> str:
        chats = self.chats()
        if self.route_by_type and kind in self.route_by_type:
            return self.route_by_type[kind]
        return chats[0] if chats else ""

    def validate(self) -> None:
        """Validate static settings; raise ValueError with a clear message."""
        if self.interval < 1:
            raise ValueError(f"INTERVAL_SEC must be >= 1, got {self.interval}")
        if self.max_per_run < 1:
            raise ValueError(f"MAX_PER_RUN must be >= 1, got {self.max_per_run}")
        if self.send_interval < 0:
            raise ValueError(
                f"SEND_INTERVAL_SEC must be >= 0, got {self.send_interval}")
        if self.max_attempts < 1:
            raise ValueError(f"MAX_ATTEMPTS must be >= 1, got {self.max_attempts}")
        if self.request_timeout < 1:
            raise ValueError(
                f"REQUEST_TIMEOUT must be >= 1, got {self.request_timeout}")
        if self.pansou_retries < 1:
            raise ValueError(
                f"PANSOU_RETRIES must be >= 1, got {self.pansou_retries}")
        if self.stale_sending_minutes < 1:
            raise ValueError(
                "STALE_SENDING_MINUTES must be >= 1, "
                f"got {self.stale_sending_minutes}")
        if self.ack_max_age_minutes < 1:
            raise ValueError(
                f"ACK_MAX_AGE_MINUTES must be >= 1, got {self.ack_max_age_minutes}")
        if self.ack_lookback < 1:
            raise ValueError(f"ACK_LOOKBACK must be >= 1, got {self.ack_lookback}")
        if self.flood_wait_max < 0:
            raise ValueError(
                f"FLOOD_WAIT_MAX_SEC must be >= 0, got {self.flood_wait_max}")
        if self.log_level not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
            raise ValueError(
                f"LOG_LEVEL must be one of DEBUG/INFO/WARNING/ERROR/CRITICAL, "
                f"got {self.log_level!r}")
        if self.log_format not in {"text", "json"}:
            raise ValueError(
                f"LOG_FORMAT must be 'text' or 'json', got {self.log_format!r}")
        if self.keyword_search_interval_min < 0:
            raise ValueError(
                "KEYWORD_SEARCH_INTERVAL_MIN must be >= 0, "
                f"got {self.keyword_search_interval_min}")
        if self.ack_failed_retry_hours < 0:
            raise ValueError(
                "ACK_FAILED_RETRY_HOURS must be >= 0, "
                f"got {self.ack_failed_retry_hours}")
        if self.alert_cooldown_minutes < 0:
            raise ValueError(
                "ALERT_COOLDOWN_MINUTES must be >= 0, "
                f"got {self.alert_cooldown_minutes}")
        if not (0 <= self.metrics_port <= 65535):
            raise ValueError(
                f"METRICS_PORT must be 0..65535, got {self.metrics_port}")

    def validate_for_send(self) -> None:
        missing = []
        if not self.chats():
            missing.append("TARGET_CHAT/TARGET_CHATS")
        if not self.session_string and not (self.api_id and self.api_hash):
            missing.append("API_ID/API_HASH (or TELETHON_SESSION)")
        if missing:
            raise ValueError("Missing required config: " + ", ".join(missing))


def build_command(cfg: Config, link: dict[str, str]) -> str:
    """Build the Telegram command text for one link.

    With ``BOT_COMMAND_TEMPLATE`` set, placeholders ``{command} {url}
    {password} {type} {note}`` are substituted. Otherwise the legacy
    ``{BOT_COMMAND} {url}`` format is used.
    """
    if cfg.bot_command_template:
        try:
            text = cfg.bot_command_template.format(
                command=cfg.bot_command,
                url=link.get("url", ""),
                password=link.get("password", ""),
                type=link.get("type", ""),
                note=link.get("note", ""),
            )
        except (KeyError, IndexError, ValueError) as exc:
            raise ValueError(
                f"Invalid BOT_COMMAND_TEMPLATE ({exc}); "
                "allowed placeholders: {command} {url} {password} {type} {note}"
            ) from exc
        return " ".join(text.split())
    return f"{cfg.bot_command} {link['url']}"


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

    def _request(self, method: str, path: str, **kwargs):
        """HTTP request with retries and exponential backoff on failures."""
        url = f"{self.cfg.pansou_url}{path}"
        retries = max(1, self.cfg.pansou_retries)
        for attempt in range(1, retries + 1):
            try:
                if method == "POST":
                    resp = self.session.post(url, **kwargs)
                else:
                    resp = self.session.get(url, **kwargs)
                if getattr(resp, "status_code", 200) >= 500 and attempt < retries:
                    raise requests.HTTPError(f"HTTP {resp.status_code}")
                resp.raise_for_status()
                return resp
            except requests.RequestException as exc:
                if attempt >= retries:
                    raise
                delay = min(30.0, 0.5 * (2 ** (attempt - 1)))
                LOG.warning(
                    "pansou %s %s failed (attempt %s/%s): %s; retry in %.1fs",
                    method, path, attempt, retries, exc, delay,
                )
                time.sleep(delay)
        raise RuntimeError("unreachable")  # pragma: no cover

    def health(self) -> dict:
        resp = self._request("GET", "/api/health", timeout=self.cfg.request_timeout)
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
        resp = self._request(
            "POST", "/api/search", json=payload,
            timeout=self.cfg.request_timeout,
        )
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
        url = normalize_url(link["url"])
        if url and url not in seen:
            seen.add(url)
            link["url"] = url
            out.append(link)
    return out


# --------------------------------------------------------------------------- #
# dedup store
# --------------------------------------------------------------------------- #
def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


@dataclass
class Claim:
    """Result of claiming a link for sending; ``prev`` is the pre-claim row."""
    prev: dict[str, Any] | None


class DedupStore:
    """SQLite-backed link state.

    Primary key is (url, chat_id) so one link can be sent to several chats.
    States:
        sending  claimed, message is being sent (placeholder against races)
        pending  sent, waiting for the retry window (only when retry enabled)
        done     no more retries (retry disabled, or max attempts reached)
        acked    bot confirmed success (ACK_ENABLED)
        failed   bot reported failure (ACK_ENABLED), or permanent failure
    """

    SCHEMA = """
        CREATE TABLE IF NOT EXISTS sent (
            url TEXT NOT NULL,
            chat_id TEXT NOT NULL DEFAULT '',
            status TEXT NOT NULL DEFAULT 'pending',
            attempts INTEGER NOT NULL DEFAULT 1,
            sent_at TEXT NOT NULL,
            last_attempt_at TEXT,
            keyword TEXT,
            password TEXT,
            type TEXT,
            note TEXT,
            title_key TEXT,
            message_id INTEGER,
            PRIMARY KEY (url, chat_id)
        );
        CREATE INDEX IF NOT EXISTS idx_sent_status ON sent(status);
        CREATE INDEX IF NOT EXISTS idx_sent_title ON sent(title_key);
        CREATE INDEX IF NOT EXISTS idx_sent_status_time
            ON sent(status, last_attempt_at);
        CREATE INDEX IF NOT EXISTS idx_sent_chat_status ON sent(chat_id, status);
        CREATE TABLE IF NOT EXISTS meta (
            key TEXT PRIMARY KEY,
            value TEXT
        );
    """

    def __init__(self, path: str):
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(p), timeout=30, isolation_level=None)
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA busy_timeout=30000")
        self.conn.execute("PRAGMA synchronous=NORMAL")
        self._migrate()

    # -- schema ------------------------------------------------------------
    def _migrate(self) -> None:
        info = list(self.conn.execute("PRAGMA table_info(sent)"))
        if not info:
            self.conn.executescript(self.SCHEMA)
            return
        cols = {r[1] for r in info}
        # Columns missing from pre-0.4 databases.
        for col, ddl in (
            ("status", "TEXT NOT NULL DEFAULT 'done'"),
            ("attempts", "INTEGER NOT NULL DEFAULT 1"),
            ("last_attempt_at", "TEXT"),
            ("chat_id", "TEXT DEFAULT ''"),
        ):
            if col not in cols:
                self.conn.execute(f"ALTER TABLE sent ADD COLUMN {col} {ddl}")
                if col == "last_attempt_at":
                    self.conn.execute(
                        "UPDATE sent SET last_attempt_at = sent_at")
        info = list(self.conn.execute("PRAGMA table_info(sent)"))
        pk_cols = [r[1] for r in info if r[5] > 0]
        if pk_cols != ["url", "chat_id"]:
            self._rebuild_composite_pk(info)
        cols = {r[1] for r in self.conn.execute("PRAGMA table_info(sent)")}
        for col, ddl in (
            ("password", "TEXT"), ("type", "TEXT"), ("note", "TEXT"),
            ("title_key", "TEXT"), ("message_id", "INTEGER"),
        ):
            if col not in cols:
                self.conn.execute(f"ALTER TABLE sent ADD COLUMN {col} {ddl}")
        self.conn.executescript(self.SCHEMA)

    def _rebuild_composite_pk(self, info: list[tuple]) -> None:
        cols = {r[1] for r in info}

        def pick(name: str, fallback: str) -> str:
            return name if name in cols else fallback

        self.conn.execute("BEGIN IMMEDIATE")
        try:
            self.conn.execute(
                """
                CREATE TABLE sent_v2 (
                    url TEXT NOT NULL,
                    chat_id TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'pending',
                    attempts INTEGER NOT NULL DEFAULT 1,
                    sent_at TEXT NOT NULL,
                    last_attempt_at TEXT,
                    keyword TEXT,
                    password TEXT,
                    type TEXT,
                    note TEXT,
                    title_key TEXT,
                    message_id INTEGER,
                    PRIMARY KEY (url, chat_id)
                )
                """
            )
            self.conn.execute(
                f"""
                INSERT INTO sent_v2 (url, chat_id, status, attempts, sent_at,
                                     last_attempt_at, keyword)
                SELECT url, COALESCE(chat_id, ''),
                       {pick('status', "'done'")},
                       {pick('attempts', '1')},
                       sent_at,
                       {pick('last_attempt_at', 'sent_at')},
                       {pick('keyword', 'NULL')}
                FROM sent
                """
            )
            self.conn.execute("DROP TABLE sent")
            self.conn.execute("ALTER TABLE sent_v2 RENAME TO sent")
            self.conn.execute("COMMIT")
        except Exception:
            self.conn.execute("ROLLBACK")
            raise

    # -- state helpers -----------------------------------------------------
    @staticmethod
    def _skip_reason(status: str, attempts: int, last_attempt: str | None,
                     max_attempts: int, retry_hours: float,
                     failed_retry_hours: float = 0.0) -> tuple[bool, str]:
        if status in ("done", "acked"):
            return True, status
        if status == "failed":
            if failed_retry_hours <= 0:
                return True, "failed"
            if attempts >= max_attempts:
                return True, "failed (max attempts)"
            if last_attempt:
                try:
                    age = (datetime.now(timezone.utc)
                           - datetime.fromisoformat(last_attempt)).total_seconds()
                except ValueError:
                    age = failed_retry_hours * 3600
                if age < failed_retry_hours * 3600:
                    return True, "failed (waiting)"
            return False, "retry (failed)"
        if status == "sending":
            return True, "sending"
        if status != "pending":
            return True, f"unknown status {status!r}"
        if attempts >= max_attempts:
            return True, "pending (max attempts)"
        if retry_hours <= 0:
            return True, "pending (retry disabled)"
        if last_attempt:
            try:
                age = (datetime.now(timezone.utc)
                       - datetime.fromisoformat(last_attempt)).total_seconds()
            except ValueError:
                age = retry_hours * 3600
            if age < retry_hours * 3600:
                return True, "pending (waiting)"
        return False, "retry"

    def should_skip(self, url: str, max_attempts: int, retry_hours: float,
                    chat_id: str | None = None,
                    failed_retry_hours: float = 0.0) -> tuple[bool, str]:
        if chat_id is None:
            row = self.conn.execute(
                "SELECT status, attempts, last_attempt_at FROM sent "
                "WHERE url = ? ORDER BY last_attempt_at DESC LIMIT 1",
                (url,),
            ).fetchone()
        else:
            row = self.conn.execute(
                "SELECT status, attempts, last_attempt_at FROM sent "
                "WHERE url = ? AND chat_id = ?",
                (url, str(chat_id)),
            ).fetchone()
        if row is None:
            return False, ""
        return self._skip_reason(row[0], row[1], row[2],
                                 max_attempts, retry_hours,
                                 failed_retry_hours)

    def claim(self, url: str, keyword: str, chat_id: str,
              link: dict[str, str], max_attempts: int, retry_hours: float,
              dedup_by_title: bool = False,
              failed_retry_hours: float = 0.0) -> Claim | None:
        """Atomically claim a link for sending.

        Writes a ``sending`` placeholder inside a BEGIN IMMEDIATE transaction.
        Returns None when the link must be skipped, otherwise a Claim whose
        ``prev`` snapshot is passed to ``abort`` on send failure.
        """
        chat = str(chat_id)
        self.conn.execute("BEGIN IMMEDIATE")
        try:
            row = self.conn.execute(
                "SELECT status, attempts, last_attempt_at, sent_at, keyword, "
                "password, type, note, title_key, message_id "
                "FROM sent WHERE url = ? AND chat_id = ?",
                (url, chat),
            ).fetchone()
            if row is not None:
                skip, _ = self._skip_reason(
                    row[0], row[1], row[2], max_attempts, retry_hours,
                    failed_retry_hours)
                if skip:
                    self.conn.execute("COMMIT")
                    return None
            tkey = title_key(link.get("note", "")) if dedup_by_title else None
            if tkey:
                other = self.conn.execute(
                    "SELECT 1 FROM sent WHERE title_key = ? AND chat_id = ? "
                    "AND NOT (url = ? AND chat_id = ?) LIMIT 1",
                    (tkey, chat, url, chat),
                ).fetchone()
                if other:
                    self.conn.execute("COMMIT")
                    return None
            now = _now_iso()
            if row is None:
                self.conn.execute(
                    "INSERT INTO sent (url, chat_id, status, attempts, sent_at, "
                    "last_attempt_at, keyword, password, type, note, title_key) "
                    "VALUES (?, ?, 'sending', 1, ?, ?, ?, ?, ?, ?, ?)",
                    (url, chat, now, now, keyword, link.get("password", ""),
                     link.get("type", ""), link.get("note", ""), tkey),
                )
                prev = None
            else:
                prev = {
                    "status": row[0], "attempts": row[1],
                    "last_attempt_at": row[2], "sent_at": row[3],
                    "keyword": row[4], "password": row[5], "type": row[6],
                    "note": row[7], "title_key": row[8], "message_id": row[9],
                }
                self.conn.execute(
                    "UPDATE sent SET status = 'sending', attempts = ?, "
                    "last_attempt_at = ?, keyword = ?, password = ?, type = ?, "
                    "note = ?, title_key = ? WHERE url = ? AND chat_id = ?",
                    (row[1] + 1, now, keyword, link.get("password", ""),
                     link.get("type", ""), link.get("note", ""),
                     tkey or row[8], url, chat),
                )
            self.conn.execute("COMMIT")
            return Claim(prev=prev)
        except Exception:
            self.conn.execute("ROLLBACK")
            raise

    def complete(self, url: str, chat_id: str, retry_enabled: bool,
                 max_attempts: int, message_id: int | None = None) -> None:
        """Mark a claimed link as successfully sent."""
        chat = str(chat_id)
        row = self.conn.execute(
            "SELECT attempts FROM sent WHERE url = ? AND chat_id = ?",
            (url, chat),
        ).fetchone()
        attempts = row[0] if row else 1
        status = "pending" if (retry_enabled and attempts < max_attempts) else "done"
        self.conn.execute(
            "UPDATE sent SET status = ?, message_id = COALESCE(?, message_id) "
            "WHERE url = ? AND chat_id = ?",
            (status, message_id, url, chat),
        )

    def abort(self, url: str, chat_id: str, prev: dict[str, Any] | None) -> None:
        """Undo a claim after a failed send (restore the previous row)."""
        chat = str(chat_id)
        if prev is None:
            self.conn.execute(
                "DELETE FROM sent WHERE url = ? AND chat_id = ?", (url, chat))
            return
        self.conn.execute(
            "UPDATE sent SET status = ?, attempts = ?, last_attempt_at = ?, "
            "sent_at = ?, keyword = ?, password = ?, type = ?, note = ?, "
            "title_key = ?, message_id = ? WHERE url = ? AND chat_id = ?",
            (prev["status"], prev["attempts"], prev["last_attempt_at"],
             prev["sent_at"], prev["keyword"], prev["password"], prev["type"],
             prev["note"], prev["title_key"], prev["message_id"], url, chat),
        )

    def recover_stale(self, minutes: int, max_attempts: int,
                      retry_enabled: bool) -> int:
        """Recover rows stuck in 'sending' (process crashed mid-send)."""
        cutoff = (
            datetime.now(timezone.utc) - timedelta(minutes=minutes)
        ).isoformat()
        rows = self.conn.execute(
            "SELECT url, chat_id, attempts FROM sent "
            "WHERE status = 'sending' AND last_attempt_at IS NOT NULL "
            "AND last_attempt_at < ?",
            (cutoff,),
        ).fetchall()
        for url, chat, attempts in rows:
            status = (
                "pending" if (retry_enabled and attempts < max_attempts) else "done"
            )
            self.conn.execute(
                "UPDATE sent SET status = ? WHERE url = ? AND chat_id = ?",
                (status, url, chat),
            )
        return len(rows)

    def mark_sent(self, url: str, keyword: str, chat_id: str,
                  max_attempts: int = 3, retry_enabled: bool = False) -> None:
        """Legacy direct mark (no sending placeholder); kept for tests/API."""
        now = _now_iso()
        chat = str(chat_id)
        row = self.conn.execute(
            "SELECT attempts FROM sent WHERE url = ? AND chat_id = ?",
            (url, chat),
        ).fetchone()
        attempts = (row[0] + 1) if row else 1
        status = "pending" if (retry_enabled and attempts < max_attempts) else "done"
        if row:
            self.conn.execute(
                "UPDATE sent SET status = ?, attempts = ?, last_attempt_at = ?, "
                "keyword = ?, chat_id = ? WHERE url = ? AND chat_id = ?",
                (status, attempts, now, keyword, chat, url, chat),
            )
        else:
            self.conn.execute(
                "INSERT INTO sent (url, chat_id, status, attempts, sent_at, "
                "last_attempt_at, keyword) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (url, chat, status, attempts, now, now, keyword),
            )

    def mark_failed(self, url: str, chat_id: str | None = None) -> None:
        if chat_id is None:
            self.conn.execute(
                "UPDATE sent SET status = 'failed' WHERE url = ?", (url,))
        else:
            self.conn.execute(
                "UPDATE sent SET status = 'failed' WHERE url = ? AND chat_id = ?",
                (url, str(chat_id)),
            )

    def mark_acked(self, url: str, chat_id: str) -> None:
        self.conn.execute(
            "UPDATE sent SET status = 'acked' WHERE url = ? AND chat_id = ?",
            (url, str(chat_id)),
        )

    def purge_older_than(self, days: int) -> int:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
        cur = self.conn.execute(
            "DELETE FROM sent WHERE sent_at < ?", (cutoff,)
        )
        return cur.rowcount

    def due_retries(self, max_attempts: int, retry_hours: float,
                    failed_retry_hours: float = 0.0
                    ) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for row in self.conn.execute(
            "SELECT url, chat_id, status, attempts, last_attempt_at, keyword, "
            "password, type, note FROM sent "
            "WHERE status IN ('pending', 'failed')"
        ):
            url, chat, status, attempts, last_attempt, kw, pw, typ, note = row
            skip, _ = self._skip_reason(
                status, attempts, last_attempt, max_attempts, retry_hours,
                failed_retry_hours)
            if not skip:
                out.append({
                    "url": url, "chat_id": chat, "keyword": kw or "",
                    "password": pw or "", "type": typ or "", "note": note or "",
                })
        return out

    def retry_candidates(self, max_attempts: int, retry_hours: float,
                         failed_retry_hours: float = 0.0) -> list[str]:
        return [r["url"] for r in self.due_retries(
            max_attempts, retry_hours, failed_retry_hours)]

    def ack_pending(self, limit: int = 500) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT url, chat_id, message_id, status, last_attempt_at, note "
            "FROM sent WHERE message_id IS NOT NULL "
            "AND status IN ('done', 'pending') "
            "ORDER BY last_attempt_at DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [
            {"url": r[0], "chat_id": r[1], "message_id": r[2], "status": r[3],
             "last_attempt_at": r[4], "note": r[5] or ""}
            for r in rows
        ]

    def count(self) -> int:
        return self.conn.execute("SELECT COUNT(*) FROM sent").fetchone()[0]

    def by_keyword(self) -> dict[str, int]:
        return {
            (r[0] or ""): r[1]
            for r in self.conn.execute(
                "SELECT keyword, COUNT(*) FROM sent GROUP BY keyword")
        }

    def list_status(self, status: str, limit: int = 10) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            "SELECT url, chat_id, attempts, last_attempt_at FROM sent "
            "WHERE status = ? ORDER BY last_attempt_at DESC LIMIT ?",
            (status, limit),
        ).fetchall()
        return [
            {"url": r[0], "chat_id": r[1], "attempts": r[2],
             "last_attempt_at": r[3]}
            for r in rows
        ]

    def stats(self, limit: int = 10) -> dict[str, Any]:
        total = self.count()
        by_status = {
            row[0]: row[1]
            for row in self.conn.execute(
                "SELECT status, COUNT(*) FROM sent GROUP BY status"
            )
        }
        recent = [
            {
                "url": r[0], "status": r[1], "attempts": r[2],
                "sent_at": r[3], "last_attempt_at": r[4], "keyword": r[5],
                "chat_id": r[6], "type": r[7],
            }
            for r in self.conn.execute(
                "SELECT url, status, attempts, sent_at, last_attempt_at, "
                "keyword, chat_id, type FROM sent "
                "ORDER BY last_attempt_at DESC LIMIT ?",
                (limit,),
            )
        ]
        return {"total": total, "by_status": by_status, "recent": recent}

    # -- meta --------------------------------------------------------------
    def get_meta(self, key: str, default: str | None = None) -> str | None:
        row = self.conn.execute(
            "SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row[0] if row else default

    def set_meta(self, key: str, value: str) -> None:
        self.conn.execute(
            "INSERT INTO meta (key, value) VALUES (?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    def get_meta_int(self, key: str, default: int = 0) -> int:
        raw = self.get_meta(key)
        if raw is None:
            return default
        try:
            return int(raw)
        except ValueError:
            return default

    def close(self) -> None:
        self.conn.close()


class _InstanceLock:
    """Exclusive non-blocking flock on <db_path>.lock (no-op on non-POSIX)."""

    def __init__(self, db_path: str):
        self.path = f"{db_path}.lock"
        self.fh: Any = None

    def acquire(self) -> bool:
        try:
            import fcntl
        except ImportError:
            return True
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.fh = open(self.path, "w")  # noqa: SIM115 (held for the lock)
        try:
            fcntl.flock(self.fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            return True
        except OSError:
            self.fh.close()
            self.fh = None
            return False

    def release(self) -> None:
        if self.fh is not None:
            try:
                import fcntl
                fcntl.flock(self.fh.fileno(), fcntl.LOCK_UN)
            except Exception:
                pass
            self.fh.close()
            self.fh = None


# --------------------------------------------------------------------------- #
# telegram sender
# --------------------------------------------------------------------------- #
def _make_session(cfg: Config):
    from telethon.sessions import SQLiteSession, StringSession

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
            ) from None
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
                    ) from None
                await client.sign_in(password=cfg.twofa_password)
            await _login_finalize(client, cfg)
            return

        # Interactive fallback (for local terminal use only).
        await client.start(phone=cfg.phone or None)
        await _login_finalize(client, cfg)


async def do_check(cfg: Config) -> None:
    pansou = PansouClient(cfg)
    try:
        health = await asyncio.to_thread(pansou.health)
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
        for chat in cfg.chats():
            entity = await client.get_entity(chat)
            LOG.info("Telegram OK: user=%s target=%s", me.id, entity.id)


def _is_flood_wait(exc: BaseException) -> bool:
    return "FloodWait" in type(exc).__name__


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
    tracked: dict[tuple[str, int], dict[str, Any]] = {}
    by_url: dict[tuple[str, str], dict[str, Any]] = {}
    by_title: dict[tuple[str, str], dict[str, Any]] = {}
    for pending in store.ack_pending():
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
        if key:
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
                if entry is None and low:
                    text_key = title_key(low) or ""
                    if text_key:
                        for (c, key), item in by_title.items():
                            if c == chat and key in text_key:
                                entry = item
                                break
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
                    LOG.warning("send FAILED %s: %s", _log_url(cfg, url), exc2)
                    return False
            else:
                store.abort(url, chat, claim.prev)
                stats["failed"] += 1
                _metric_inc("failed_total")
                LOG.warning(
                    "FloodWait %ss exceeds FLOOD_WAIT_MAX_SEC=%s; giving up "
                    "this link", wait, cfg.flood_wait_max)
                return False
        else:
            store.abort(url, chat, claim.prev)
            stats["failed"] += 1
            _metric_inc("failed_total")
            LOG.warning("send FAILED %s: %s", _log_url(cfg, url), exc)
            return False

    store.complete(
        url, chat, retry_enabled, cfg.max_attempts,
        message_id=getattr(msg, "id", None),
    )
    stats["sent"] += 1
    _metric_inc("sent_total")
    LOG.info("sent: %s", _log_url(cfg, url))
    return True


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
                    keywords: list[str], client=None) -> dict[str, int]:
    """One round: due retries, then every due keyword with fair quotas.

    ``client`` may be a long-lived Telegram client owned by the daemon; when
    omitted (``once``), a client is created and closed for this round only.
    """
    stats = {"sent": 0, "skipped": 0, "failed": 0, "searched": 0}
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

        pansou = PansouClient(cfg)
        client_ctx = client
        own_client = False
        if not cfg.dry_run:
            cfg.validate_for_send()
            if client_ctx is None:
                client_ctx = make_client(cfg)
                own_client = True
                await client_ctx.connect()
            if not await client_ctx.is_user_authorized():
                raise RuntimeError("Telegram not authorized, run `login` first")
            for chat in cfg.chats():
                await client_ctx.get_entity(chat)  # fail fast on bad chat
            if cfg.ack_enabled:
                try:
                    await reconcile_acks(client_ctx, cfg, store)
                except Exception as exc:
                    LOG.warning("ack reconcile failed: %s", exc)
        try:
            tried: set[tuple[str, str]] = set()

            async def _maybe_sleep() -> None:
                if cfg.send_interval > 0 and not cfg.dry_run:
                    await asyncio.sleep(cfg.send_interval)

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
                if await _deliver(cfg, store, client_ctx, link, chat,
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
                links = await asyncio.to_thread(pansou.search, kw)
                results[kw] = links
                stats["searched"] += len(links)
                _metric_inc("searched_total", len(links))
                LOG.info("got %s unique links", len(links))
                for link in links[:20]:
                    LOG.debug("  [%s] %s %s", link["type"],
                              _log_url(cfg, link["url"]), link["password"])
                before_sent = stats["sent"]
                sent_kw = 0
                for link in links:
                    if stats["sent"] >= cfg.max_per_run or sent_kw >= quota:
                        break
                    chat = cfg.chat_for_type(link["type"])
                    if await _deliver(cfg, store, client_ctx, link, chat, kw,
                                      retry_enabled, stats, tried):
                        sent_kw += 1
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
                        if await _deliver(cfg, store, client_ctx, link, chat,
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


async def send_alert(cfg: Config, text: str, client=None) -> None:
    """Best-effort alert message to the first target chat (never raises)."""
    if cfg.dry_run:
        LOG.info("[DRY_RUN] alert: %s", text)
        return
    try:
        cfg.validate_for_send()
        if client is not None:
            await client.send_message(cfg.chats()[0], text)
            LOG.info("alert sent: %s", text)
            return
        client = make_client(cfg)
        async with client:
            await client.connect()
            if not await client.is_user_authorized():
                return
            await client.send_message(cfg.chats()[0], text)
            LOG.info("alert sent: %s", text)
    except Exception as exc:  # never let an alert break the daemon
        LOG.warning("alert send FAILED: %s", exc)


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
        client = make_client(cfg)
        await client.connect()
        if not await client.is_user_authorized():
            raise RuntimeError("Telegram not authorized, run `login` first")
        for chat in cfg.chats():
            await client.get_entity(chat)

    metrics_task = None
    if cfg.metrics_port > 0:
        metrics_task = asyncio.create_task(_metrics_server(cfg, store, stop))
        LOG.info("metrics endpoint on http://%s:%s/metrics",
                 cfg.metrics_host, cfg.metrics_port)

    consecutive_failed = 0
    alerting = False
    last_alert = 0.0
    LOG.info("daemon started: interval=%ss keywords=%s", cfg.interval,
             cfg.keywords)
    try:
        while not stop.is_set():
            failed_round = 0
            try:
                if client is not None and not client.is_connected():
                    await client.connect()
                stats = await run_round(cfg, store, cfg.keywords, client=client)
                _metric_inc("rounds_total")
                LOG.info("round done: sent=%s skipped=%s failed=%s",
                         stats["sent"], stats["skipped"], stats["failed"])
                if stats["failed"] > 0:
                    failed_round = 1
            except Exception as exc:
                LOG.exception("round error: %s", exc)
                failed_round = 1
                _metric_inc("rounds_failed_total")

            if cfg.dedup_ttl_days > 0:
                try:
                    removed = store.purge_older_than(cfg.dedup_ttl_days)
                    if removed:
                        LOG.info("purged %s old dedup rows", removed)
                except Exception as exc:
                    LOG.warning("purge failed: %s", exc)

            if cfg.alert_after_failed_rounds > 0:
                if failed_round:
                    consecutive_failed += 1
                else:
                    if alerting:
                        await send_alert(
                            cfg,
                            "pansou-leech-bridge: 已恢复，发送恢复正常",
                            client=client)
                        alerting = False
                    consecutive_failed = 0
                if consecutive_failed >= cfg.alert_after_failed_rounds:
                    now = time.monotonic()
                    cooldown = cfg.alert_cooldown_minutes * 60
                    if last_alert == 0.0 or now - last_alert >= cooldown:
                        await send_alert(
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


async def do_status(cfg: Config) -> None:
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
        await _deliver(cfg, store, None, link, chat, "manual",
                       False, stats, tried)
    else:
        cfg.validate_for_send()
        client = make_client(cfg)
        await client.connect()
        try:
            if not await client.is_user_authorized():
                raise RuntimeError("Telegram not authorized, run `login` first")
            await client.get_entity(chat)
            await _deliver(cfg, store, client, link, chat, "manual",
                           False, stats, tried)
        finally:
            await client.disconnect()
    if stats["sent"]:
        print(f"sent: {link['url']}")
    elif stats["skipped"]:
        print(f"skipped (already sent): {link['url']}")
    else:
        raise RuntimeError(f"send failed: {link['url']}")


async def run(cfg: Config, command: str, extra: list[str] | None = None) -> None:
    extra = extra or []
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
            links = await asyncio.to_thread(pansou.search, kw)
            print(json.dumps({"keyword": kw, "count": len(links), "links": links},
                             ensure_ascii=False, indent=2))
        return
    if command == "ping":
        do_ping(cfg)
        return
    if command == "status":
        await do_status(cfg)
        return

    store = DedupStore(cfg.db_path)
    try:
        if command == "send":
            if not extra:
                raise ValueError("usage: bridge.py send <url> [password]")
            await do_send(cfg, store, extra[0],
                          extra[1] if len(extra) > 1 else "")
            return
        if not cfg.keywords:
            raise ValueError("KEYWORDS is required for once/daemon")
        if command == "once":
            stats = await run_round(cfg, store, cfg.keywords)
            LOG.info("round done: sent=%s skipped=%s failed=%s",
                     stats["sent"], stats["skipped"], stats["failed"])
            return
        await daemon(cfg, store)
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
                 "send", "status", "ping"],
    )
    parser.add_argument("extra", nargs="*",
                        help="extra args (send: <url> [password])")
    args = parser.parse_args()
    load_env_file()
    try:
        load_config_file()
        cfg = Config.from_env()
    except ValueError as exc:
        print(f"config error: {exc}", file=sys.stderr)
        return 2
    _setup_logging(cfg)
    try:
        cfg.validate()
        asyncio.run(run(cfg, args.command, args.extra))
    except (ValueError, RuntimeError) as exc:
        LOG.error("%s", exc)
        return 2
    except KeyboardInterrupt:
        LOG.info("interrupted")
        return 130
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
