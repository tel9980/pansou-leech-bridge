"""Alert delivery: file, webhook and Telegram."""
from __future__ import annotations

import asyncio
import logging
from pathlib import Path

import pansou_bridge as _pb

from .config import Config
from .store import _now_iso

LOG = logging.getLogger("bridge")

def _write_alert_file(cfg: Config, text: str) -> None:
    try:
        p = Path(cfg.alert_file)
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a", encoding="utf-8") as fh:
            fh.write(f"{_now_iso()} {text}\n")
    except Exception as exc:  # never let an alert break the daemon
        LOG.debug("alert file write failed: %s", exc)


def _post_webhook(url: str, text: str) -> None:
    _pb.requests.post(url, json={"text": text}, timeout=10)


async def send_alert(cfg: Config, text: str, client=None) -> None:
    """Best-effort alert: local file + webhook + Telegram (never raises)."""
    if cfg.dry_run:
        LOG.info("[DRY_RUN] alert: %s", text)
        return
    _write_alert_file(cfg, text)
    if cfg.alert_webhook_url:
        try:
            await asyncio.to_thread(
                _post_webhook, cfg.alert_webhook_url, text)
        except Exception as exc:
            LOG.warning("alert webhook FAILED: %s", exc)
    try:
        cfg.validate_for_send()
        if client is not None:
            await client.send_message(cfg.chats()[0], text)
            LOG.info("alert sent: %s", text)
            return
        client = _pb.make_client(cfg)
        async with client:
            await client.connect()
            if not await client.is_user_authorized():
                return
            await client.send_message(cfg.chats()[0], text)
            LOG.info("alert sent: %s", text)
    except Exception as exc:  # never let an alert break the daemon
        LOG.warning("alert send FAILED: %s", exc)


