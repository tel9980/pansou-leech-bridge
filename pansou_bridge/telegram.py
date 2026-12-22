"""Telegram client creation and login/check helpers."""
from __future__ import annotations

import asyncio
import logging
from pathlib import Path

import pansou_bridge as _pb

from .config import Config

LOG = logging.getLogger("bridge")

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


_CODE_TARGETS = {
    "SentCodeTypeApp": "已登录的 Telegram 客户端（聊天列表里的「Telegram」官方会话）",
    "SentCodeTypeSms": "短信",
    "SentCodeTypeCall": "电话语音",
    "SentCodeTypeFlashCall": "未接来电",
    "SentCodeTypeMissedCall": "未接来电",
    "SentCodeTypeFragmentSms": "短信",
    "SentCodeTypeEmailCode": "邮箱",
}


async def do_send_code(cfg: Config) -> None:
    """Step 1 of non-interactive login: request a Telegram login code."""
    if not (cfg.api_id and cfg.api_hash and cfg.phone):
        raise ValueError("sendcode requires API_ID, API_HASH and PHONE in .env")
    client = _pb.make_client(cfg)
    async with client:
        await client.connect()
        sent = await client.send_code_request(
            cfg.phone, force_sms=cfg.sendcode_force_sms)
        kind = type(getattr(sent, "type", None)).__name__
        target = _CODE_TARGETS.get(kind, kind)
        LOG.info(
            "Code sent to %s via %s; fill LOGIN_CODE in .env, then run `login`",
            cfg.phone, target)
        if kind == "SentCodeTypeApp" and not cfg.sendcode_force_sms:
            LOG.info(
                "验证码发到了已登录的 Telegram 客户端（不是短信）。"
                "若确实收不到短信，可设 SENDCODE_FORCE_SMS=true 再跑一次 sendcode")
        print(f"PHONE_HASH={sent.phone_hash}  # fill into .env PHONE_HASH")


async def do_login(cfg: Config) -> None:
    """Complete login using LOGIN_CODE from .env; interactive fallback."""
    from telethon.errors import SessionPasswordNeededError

    if not (cfg.api_id and cfg.api_hash):
        raise ValueError("login requires API_ID and API_HASH")
    client = _pb.make_client(cfg)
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
    pansou = _pb.PansouClient(cfg)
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
    client = _pb.make_client(cfg)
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


_AUTH_ERROR_MARKERS = (
    "AuthKeyUnregistered", "AuthKeyInvalid", "AuthKeyDuplicated",
    "UserDeactivated", "SessionRevoked", "SessionExpired", "Unauthorized",
)


def _is_auth_error(exc: BaseException) -> bool:
    """True when the Telegram session itself is dead (needs a new login)."""
    name = type(exc).__name__
    if any(marker in name for marker in _AUTH_ERROR_MARKERS):
        return True
    return "not authorized" in str(exc).lower()


