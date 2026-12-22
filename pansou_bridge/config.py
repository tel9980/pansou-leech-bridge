"""Configuration: env/config.toml loading, URL helpers, Config."""
from __future__ import annotations

import hashlib
import logging
import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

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
    sendcode_force_sms: bool = False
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
    ack_title_fallback: bool = True
    ack_title_min_chars: int = 6
    ack_pending_limit: int = 500

    # flood wait
    flood_wait_max: int = 300

    # alerting
    alert_after_failed_rounds: int = 3  # 0 = disabled
    alert_cooldown_minutes: int = 60    # 0 = no cooldown
    log_redact_urls: bool = True
    alert_webhook_url: str = ""
    alert_file: str = "./data/alerts.log"
    alert_on_start: bool = False
    alert_db_size_mb: int = 0
    alert_empty_rounds: int = 0

    # keyword scheduling (0 = search every round)
    keyword_search_interval_min: float = 0.0

    # bot-reported failures may be retried after this many hours (0 = never)
    ack_failed_retry_hours: float = 0.0

    # Prometheus metrics endpoint (0 = disabled)
    metrics_port: int = 0
    metrics_host: str = "127.0.0.1"
    metrics_token: str = ""

    # search result cache (0 = disabled)
    search_cache_minutes: float = 0.0

    # send pacing
    send_jitter_sec: float = 0.0
    send_concurrency: int = 1

    # db maintenance
    db_vacuum_on_purge: bool = True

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
            sendcode_force_sms=_bool(_value("SENDCODE_FORCE_SMS")),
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
            ack_title_fallback=_bool(_value("ACK_TITLE_FALLBACK"), True),
            ack_title_min_chars=_env_int("ACK_TITLE_MIN_CHARS", 6),
            ack_pending_limit=_env_int("ACK_PENDING_LIMIT", 500),
            ack_failed_retry_hours=_env_float("ACK_FAILED_RETRY_HOURS", 0.0),
            flood_wait_max=_env_int("FLOOD_WAIT_MAX_SEC", 300),
            alert_after_failed_rounds=_env_int("ALERT_AFTER_FAILED_ROUNDS", 3),
            alert_cooldown_minutes=_env_int("ALERT_COOLDOWN_MINUTES", 60),
            log_redact_urls=_bool(_value("LOG_REDACT_URLS"), True),
            alert_webhook_url=_env("ALERT_WEBHOOK_URL"),
            alert_file=_value("ALERT_FILE") or "./data/alerts.log",
            alert_on_start=_bool(_value("ALERT_ON_START")),
            alert_db_size_mb=_env_int("ALERT_DB_SIZE_MB", 0),
            alert_empty_rounds=_env_int("ALERT_EMPTY_ROUNDS", 0),
            keyword_search_interval_min=_env_float(
                "KEYWORD_SEARCH_INTERVAL_MIN", 0.0),
            metrics_port=_env_int("METRICS_PORT", 0),
            metrics_host=_value("METRICS_HOST") or "127.0.0.1",
            metrics_token=_env("METRICS_TOKEN"),
            search_cache_minutes=_env_float("SEARCH_CACHE_MINUTES", 0.0),
            send_jitter_sec=_env_float("SEND_JITTER_SEC", 0.0),
            send_concurrency=_env_int("SEND_CONCURRENCY", 1),
            db_vacuum_on_purge=_bool(_value("DB_VACUUM_ON_PURGE"), True),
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
        if self.ack_title_min_chars < 1:
            raise ValueError(
                "ACK_TITLE_MIN_CHARS must be >= 1, "
                f"got {self.ack_title_min_chars}")
        if self.ack_pending_limit < 1:
            raise ValueError(
                f"ACK_PENDING_LIMIT must be >= 1, got {self.ack_pending_limit}")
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
        if self.alert_db_size_mb < 0:
            raise ValueError(
                f"ALERT_DB_SIZE_MB must be >= 0, got {self.alert_db_size_mb}")
        if self.alert_empty_rounds < 0:
            raise ValueError(
                "ALERT_EMPTY_ROUNDS must be >= 0, "
                f"got {self.alert_empty_rounds}")
        if self.search_cache_minutes < 0:
            raise ValueError(
                "SEARCH_CACHE_MINUTES must be >= 0, "
                f"got {self.search_cache_minutes}")
        if self.send_jitter_sec < 0:
            raise ValueError(
                f"SEND_JITTER_SEC must be >= 0, got {self.send_jitter_sec}")
        if self.send_concurrency < 1:
            raise ValueError(
                f"SEND_CONCURRENCY must be >= 1, got {self.send_concurrency}")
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


