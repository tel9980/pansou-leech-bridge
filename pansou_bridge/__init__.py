"""pansou_bridge — Telegram bot for pushing pansou links into chats."""
# ruff: noqa: F401
from __future__ import annotations

import argparse
import asyncio
import contextlib
import hashlib
import json
import logging
import os
import random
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

from . import alerts as _alerts
from . import cli as _cli
from . import config as _config
from . import daemon as _daemon
from . import deliver as _deliver_mod
from . import metrics as _metrics
from . import pansou as _pansou
from . import rounds as _rounds
from . import store as _store
from . import telegram as _telegram
from .alerts import (
    _post_webhook,
    _write_alert_file,
    send_alert,
)
from .cli import (
    _JsonFormatter,
    _setup_logging,
    do_ping,
    do_send,
    do_status,
    main,
    run,
)
from .config import (
    _DEFAULT_ACK_FAILURE,
    _DEFAULT_ACK_SUCCESS,
    _FILE_CONFIG,
    _QUALITY_TOKENS,
    _TRACKING_PARAMS,
    LOG,
    SECRET_ENV_VARS,
    Config,
    _bool,
    _env,
    _env_float,
    _env_int,
    _guess_type,
    _parse_proxy,
    _parse_route_map,
    _split,
    _value,
    build_command,
    load_config_file,
    load_env_file,
    normalize_url,
    redact_url,
    title_key,
)
from .daemon import (
    daemon,
)
from .deliver import (
    _URL_RE,
    _deliver,
    _deliver_batch,
    _reply_to_id,
    reconcile_acks,
)
from .metrics import (
    _METRIC_HELP,
    _METRICS,
    _METRICS_LABELED,
    _log_url,
    _metric_inc,
    _metric_inc_labeled,
    _metrics_handler,
    _metrics_server,
    render_metrics,
)
from .pansou import (
    PansouClient,
    _dedupe,
)
from .rounds import (
    _keyword_due,
    _mark_keyword_searched,
    run_round,
)
from .store import (
    Claim,
    DedupStore,
    _InstanceLock,
    _now_iso,
)
from .telegram import (
    _AUTH_ERROR_MARKERS,
    _is_auth_error,
    _is_flood_wait,
    _login_finalize,
    _make_session,
    do_check,
    do_login,
    do_send_code,
    make_client,
)

for _mod in (_config, _store, _pansou, _metrics, _telegram, _deliver_mod,
             _rounds, _alerts, _daemon, _cli):
    for _name in dir(_mod):
        if not _name.startswith("__"):
            globals()[_name] = getattr(_mod, _name)

__all__ = [n for n in globals() if not n.startswith('__')]
