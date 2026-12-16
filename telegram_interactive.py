"""Interactive Telegram bot for SECURE-RISE demo accounts.

Separate from the trading engine: this module only talks to Telegram and the
same MongoDB collections the website uses. Demo trading itself is still
executed by bot_engine.py from bot_configs documents.
"""
from __future__ import annotations

import asyncio
import re
import secrets
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Optional

from bson import ObjectId
from pymongo import ReturnDocument

from config import config
from database import col
from logging_config import get_logger
from telegram_client import (
    TelegramAPIError,
    TelegramRateLimitError,
    TelegramUncertainError,
    answer_callback_query,
    delete_message,
    get_chat_member,
    get_updates,
    send_message as tg_send_message,
)
from tg_trade_progress import maybe_start_trade_progress

log = get_logger("tg_interactive")

USERS = "users"
SESSIONS = "tg_bot_sessions"
BOT_CONFIGS = "bot_configs"
AUTO_BOT_CONFIGS = "auto_bot_configs"
ACTIVITY = "bot_activity_logs"
MARKET_STATUS = "market_status"

EMAIL_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
DEMO_RESET_BALANCE = 10000.0
TG_CHANNEL_URL = "https://t.me/secure_rise_broker"
TG_CHANNEL_USERNAME = "secure_rise_broker"
TG_ADMIN_USERNAME = "@SecureriseOfficial"
WEB_CONTACT_URL = "https://securerise.vercel.app/landing-page/contact-us"
FORGOT_PASSWORD_URL = "https://securerise.vercel.app/auth-page/forgot-password"

TRANSITIONS = {
    "start": {"from": ["stopped", "paused", "error"], "to": "active"},
    "pause": {"from": ["active"], "to": "paused"},
    "resume": {"from": ["paused"], "to": "active"},
    "stop": {"from": ["active", "paused", "starting", "error"], "to": "stopped"},
}


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _kb(rows: list[list[tuple[str, str]]]) -> dict[str, Any]:
    return {
        "inline_keyboard": [
            [{"text": text, "callback_data": data} for text, data in row]
            for row in rows
        ]
    }


def _auth_keyboard() -> dict[str, Any]:
    return _kb([
        [("Create Account", "auth:register"), ("Login", "auth:login")],
        [("Forgot Password", "menu:forgot"), ("Live Trading Website", "menu:live")],
        [("Contact Support", "menu:support")],
    ])


def _main_keyboard() -> dict[str, Any]:
    return _kb([
        [("Demo Trading", "menu:demo"), ("My Balance", "menu:balance")],
        [("Bot Status", "menu:status"), ("Live Trading", "menu:live")],
        [("Contact Support", "menu:support"), ("Logout", "menu:logout")],
    ])


def _demo_keyboard() -> dict[str, Any]:
    return _kb([
        [("Activate Demo Bot", "demo:activate"), ("Reset Demo Balance", "demo:reset")],
        [("Edit Demo Balance", "demo:balance_edit"), ("Stake / TP / SL", "demo:settings")],
        [("Start Bot", "bot:start"), ("Pause Bot", "bot:pause")],
        [("Resume Bot", "bot:resume"), ("Stop Bot", "bot:stop")],
        [("My Balance", "menu:balance"), ("Bot Status", "menu:status")],
        [("Main Menu", "menu:main")],
    ])


def _settings_keyboard() -> dict[str, Any]:
    return _kb([
        [("Set Stake", "set:stake"), ("Set Take Profit", "set:tp")],
        [("Set Stop Loss", "set:sl"), ("Martingale", "mg:menu")],
        [("Cancel", "set:cancel"), ("Back", "menu:demo")],
    ])


def _martingale_keyboard(enabled: bool) -> dict[str, Any]:
    toggle_label = "Disable Martingale" if enabled else "Enable Martingale"
    return _kb([
        [(toggle_label, "mg:toggle"), ("Set Multiplier", "mg:multiplier")],
        [("Set Max Steps", "mg:steps"), ("Back", "mg:back")],
        [("Demo Menu", "menu:demo")],
    ])


async def _tg_send(
    chat_id: Any,
    text: str,
    *,
    reply_markup: Optional[dict[str, Any]] = None,
    parse_mode: Optional[str] = None,
) -> dict[str, Any]:
    """Send a bot message and keep the chat clean by deleting older bot messages.

    Report images are sent by user_report_delivery.py and are not tracked here,
    so trading report photos are never deleted by this cleanup.
    """
    session = await col(SESSIONS).find_one({"chatId": chat_id})
    old_ids = list((session or {}).get("botMessageIds") or [])
    result = await tg_send_message(chat_id, text, reply_markup=reply_markup, parse_mode=parse_mode)
    new_id = result.get("message_id") if isinstance(result, dict) else None
    if session is not None:
        for old_id in old_ids:
            await delete_message(chat_id, old_id)
        await col(SESSIONS).update_one(
            {"_id": session["_id"]},
            {"$set": {"botMessageIds": [new_id] if new_id else [], "updatedAt": _now()}},
        )
    return result


def _support_keyboard() -> dict[str, Any]:
    return {
        "inline_keyboard": [
            [{"text": "Join TG Channel", "url": TG_CHANNEL_URL}],
            [{"text": "Message Admin", "url": f"https://t.me/{TG_ADMIN_USERNAME.lstrip('@')}"}],
            [{"text": "Web Contact Us", "url": WEB_CONTACT_URL}],
            [{"text": "Main Menu", "callback_data": "menu:main"}],
        ]
    }


def _join_keyboard() -> dict[str, Any]:
    return {
        "inline_keyboard": [
            [{"text": "Join Channel", "url": TG_CHANNEL_URL}],
            [{"text": "I Joined — Check Again", "callback_data": "channel:recheck"}],
            [{"text": "Contact Support", "callback_data": "menu:support"}],
        ]
    }


def _channel_chat_id() -> str:
    raw = (config.telegram_channel_id or "").strip()
    if not raw:
        raw = TG_CHANNEL_USERNAME
    raw = raw.replace("https://t.me/", "").replace("http://t.me/", "").strip().lstrip("@")
    if raw.startswith("-") or raw.isdigit():
        return raw
    return f"@{raw}"


async def _channel_member_ok(telegram_id: str) -> bool:
    try:
        member = await get_chat_member(_channel_chat_id(), telegram_id)
    except TelegramRateLimitError:
        raise
    except Exception as exc:  # noqa: BLE001
        log.warning("Channel membership check failed for %s: %s", telegram_id, exc)
        return False
    status = str(member.get("status") or "").lower()
    if status in ("creator", "administrator", "member"):
        return True
    if status == "restricted":
        return bool(member.get("is_member"))
    return False


async def _require_channel(session: dict, chat_id: Any) -> bool:
    telegram_id = str(session.get("telegramId") or "")
    if telegram_id and await _channel_member_ok(telegram_id):
        return True
    await _tg_send(
        chat_id,
        "You must join our Telegram channel before using the bot.\n\n"
        f"Channel: {TG_CHANNEL_URL}\n"
        f"Admin: {TG_ADMIN_USERNAME}",
        reply_markup=_join_keyboard(),
    )
    return False


async def _send_support(chat_id: Any) -> None:
    await _tg_send(
        chat_id,
        "Contact support\n\n"
        f"Telegram channel: {TG_CHANNEL_URL}\n"
        f"Message admin: {TG_ADMIN_USERNAME}\n"
        f"Web contact: {WEB_CONTACT_URL}",
        reply_markup=_support_keyboard(),
    )


def _forgot_keyboard() -> dict[str, Any]:
    return {
        "inline_keyboard": [
            [{"text": "Reset Password on Website", "url": FORGOT_PASSWORD_URL}],
            [{"text": "Back", "callback_data": "menu:main"}],
        ]
    }


async def _send_forgot(chat_id: Any) -> None:
    await _tg_send(
        chat_id,
        "Forgot your password?\n\nPlease reset it on the Secure Rise website.",
        reply_markup=_forgot_keyboard(),
    )


async def _get_session(telegram_id: str) -> Optional[dict]:
    return await col(SESSIONS).find_one({"telegramId": telegram_id})


async def _upsert_session(
    telegram_id: str,
    chat_id: Any,
    *,
    username: Optional[str] = None,
    first_name: Optional[str] = None,
) -> dict:
    now = _now()
    await col(SESSIONS).update_one(
        {"telegramId": telegram_id},
        {
            "$set": {
                "chatId": chat_id,
                "telegramUsername": username,
                "telegramFirstName": first_name,
                "updatedAt": now,
            },
            "$setOnInsert": {
                "telegramId": telegram_id,
                "state": "idle",
                "data": {},
                "userId": None,
                "botMessageIds": [],
                "createdAt": now,
            },
        },
        upsert=True,
    )
    doc = await _get_session(telegram_id)
    return doc or {"telegramId": telegram_id, "chatId": chat_id, "state": "idle", "data": {}}


async def _set_state(telegram_id: str, state: str, data: Optional[dict] = None) -> None:
    await col(SESSIONS).update_one(
        {"telegramId": telegram_id},
        {"$set": {"state": state, "data": data or {}, "updatedAt": _now()}},
    )


async def _link_telegram(user: dict, session: dict) -> None:
    try:
        await col(USERS).update_one(
            {"_id": user["_id"]},
            {
                "$set": {
                    "telegramId": session.get("telegramId"),
                    "telegramChatId": session.get("chatId"),
                    "telegramUsername": session.get("telegramUsername"),
                    "updatedAt": _now(),
                }
            },
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("Failed to link telegram id to user %s: %s", user.get("_id"), exc)


async def _current_user(session: dict) -> Optional[dict]:
    user_id = session.get("userId")
    if not user_id:
        return None
    try:
        oid = user_id if isinstance(user_id, ObjectId) else ObjectId(str(user_id))
    except Exception:
        return None
    return await col(USERS).find_one({"_id": oid})


async def _require_user(session: dict, chat_id: Any):
    user = await _current_user(session)
    if not user:
        await _tg_send(
            chat_id,
            "Please create an account or login first.",
            reply_markup=_auth_keyboard(),
        )
        return None
    return user


async def _hash_password(password: str) -> Optional[str]:
    try:
        import bcrypt
    except Exception:  # noqa: BLE001
        return None
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt(rounds=12)).decode("utf-8")


async def _verify_password(password: str, password_hash: str) -> bool:
    try:
        import bcrypt
    except Exception:  # noqa: BLE001
        return False
    try:
        return bcrypt.checkpw(password.encode("utf-8"), password_hash.encode("utf-8"))
    except Exception:  # noqa: BLE001
        return False


def _email_taken_query(email: str) -> dict:
    return {"email": {"$regex": f"^{re.escape(email)}$", "$options": "i"}}


async def _create_user(username: str, email: str, password_hash: str, session: dict):
    if await col(USERS).find_one(_email_taken_query(email)):
        return None, "An account with this email already exists. Use /login."
    if await col(USERS).find_one({"username": username}):
        return None, "That username is already taken. Send /register to try another one."
    now = _now()
    user_doc = {
        "username": username,
        "email": email,
        "password": password_hash,
        "accountBalance": 20,
        "demoTradingBalance": DEMO_RESET_BALANCE,
        "liveTradingBalance": 0,
        "welcomeBonus": 20,
        "totalProfits": 0,
        "totalWithdrawal": 0,
        "totalDeposit": 0,
        "giftPercents": 0,
        "role": ["user"],
        "isActive": True,
        "profileImage": "/favicon.ico",
        "coverImage": f"/BANNER_IMG/banner{1 + secrets.randbelow(8)}.jfif",
        "fullName": " ".join(
            part for part in [session.get("telegramFirstName"), session.get("telegramUsername")] if part
        ) or None,
        "telegramId": session.get("telegramId"),
        "telegramChatId": session.get("chatId"),
        "telegramUsername": session.get("telegramUsername"),
        "createdAt": now,
        "updatedAt": now,
    }
    result = await col(USERS).insert_one(user_doc)
    user_doc["_id"] = result.inserted_id
    return user_doc, None


async def _login_user(email: str, password: str, session: dict):
    user = await col(USERS).find_one(_email_taken_query(email))
    if not user:
        return None, "Invalid email or password."
    stored = user.get("password") or ""
    if not await _verify_password(password, stored):
        return None, "Invalid email or password."
    await _link_telegram(user, session)
    return user, None


def _money(value: Any) -> str:
    try:
        return f"${float(value or 0):,.2f}"
    except Exception:  # noqa: BLE001
        return "$0.00"


async def _user_summary(user: dict) -> str:
    name = user.get("fullName") or user.get("username") or user.get("email") or " trader"
    demo_active = "yes" if user.get("demoBotActivated") else "no"
    return (
        f"Welcome, {name}.\n"
        f"Email: {user.get('email')}\n"
        f"Account balance: {_money(user.get('accountBalance'))}\n"
        f"Demo balance: {_money(user.get('demoTradingBalance'))}\n"
        f"Live balance: {_money(user.get('liveTradingBalance'))}\n"
        f"Demo bot activated: {demo_active}"
    )


async def _send_main_menu(chat_id: Any, session: dict, edit: bool = False) -> None:
    user = await _current_user(session)
    if not user:
        await _tg_send(
            chat_id,
            "Welcome to Secure Rise Bot.\n\nCreate an account or login to activate your free demo trading bot.",
            reply_markup=_auth_keyboard(),
        )
        return
    await _tg_send(chat_id, await _user_summary(user), reply_markup=_main_keyboard())


async def _send_balance(chat_id: Any, user: dict) -> None:
    live_bot = user.get("liveBot") or {}
    live_expiry = live_bot.get("expiresAt")
    live_line = "not active"
    if live_expiry:
        live_line = f"active until {live_expiry}"
    await _tg_send(
        chat_id,
        "Balances\n"
        f"Account: {_money(user.get('accountBalance'))}\n"
        f"Demo trading: {_money(user.get('demoTradingBalance'))}\n"
        f"Live trading: {_money(user.get('liveTradingBalance'))}\n"
        f"Live bot: {live_line}\n"
        f"Demo bot activated: {'yes' if user.get('demoBotActivated') else 'no'}",
        reply_markup=_main_keyboard(),
    )


async def _get_demo_config(user_id: str) -> Optional[dict]:
    return await col(BOT_CONFIGS).find_one({"userId": user_id, "accountMode": "demo"})


async def _send_status(chat_id: Any, user: dict) -> None:
    uid = str(user["_id"])
    cfg = await _get_demo_config(uid)
    status = (cfg or {}).get("status") or "stopped"
    stake = (cfg or {}).get("stakeAmount") or config.default_stake
    risk = (cfg or {}).get("riskLimits") or {}
    worker = await col(MARKET_STATUS).find_one({"key": "worker"})
    engine = await col(MARKET_STATUS).find_one({"key": "bot_engine"})
    worker_alive = bool(worker and worker.get("alive"))
    await _tg_send(
        chat_id,
        "Bot status\n"
        f"Demo bot: {status}\n"
        f"Stake: {_money(stake)}\n"
        f"Take profit: {_money(risk.get('takeProfit')) if risk.get('takeProfit') is not None else 'disabled'}\n"
        f"Stop loss: {_money(risk.get('stopLoss')) if risk.get('stopLoss') is not None else 'disabled'}\n"
        f"Run id: {(cfg or {}).get('botRunId') or 'none'}\n"
        f"Worker alive: {'yes' if worker_alive else 'no'}\n"
        f"Bot engine standby: {'yes' if (engine or {}).get('standby') else 'no'}",
        reply_markup=_main_keyboard(),
    )


async def _send_demo_menu(chat_id: Any, user: dict) -> None:
    uid = str(user["_id"])
    cfg = await _get_demo_config(uid)
    status = (cfg or {}).get("status") or "stopped"
    stake = (cfg or {}).get("stakeAmount") or config.default_stake
    risk = (cfg or {}).get("riskLimits") or {}
    mg = (cfg or {}).get("martingale") or {}
    activated = "yes" if user.get("demoBotActivated") else "no"
    await _tg_send(
        chat_id,
        "Demo trading\n"
        f"Demo bot activated: {activated}\n"
        f"Demo balance: {_money(user.get('demoTradingBalance'))}\n"
        f"Bot status: {status}\n"
        f"Stake: {_money(stake)}\n"
        f"Take profit: {_money(risk.get('takeProfit')) if risk.get('takeProfit') is not None else 'disabled'}\n"
        f"Stop loss: {_money(risk.get('stopLoss')) if risk.get('stopLoss') is not None else 'disabled'}\n"
        f"Martingale: {'on' if mg.get('enabled') else 'off'}\n\n"
        "Use the buttons below. Live funding/trading is on the website.",
        reply_markup=_demo_keyboard(),
    )


async def _send_settings(chat_id: Any, user: dict) -> None:
    uid = str(user["_id"])
    cfg = await _get_demo_config(uid)
    stake = (cfg or {}).get("stakeAmount") or config.default_stake
    risk = (cfg or {}).get("riskLimits") or {}
    mg = (cfg or {}).get("martingale") or {}
    tp = risk.get("takeProfit")
    sl = risk.get("stopLoss")
    await _tg_send(
        chat_id,
        "Trading settings\n"
        f"Stake: {_money(stake)}\n"
        f"Take profit: {_money(tp) if tp is not None else 'disabled'}\n"
        f"Stop loss: {_money(sl) if sl is not None else 'disabled'}\n"
        f"Martingale: {'on' if mg.get('enabled') else 'off'}"
        f" (x{mg.get('multiplier', 2)}, max {mg.get('maxSteps', 3)} steps)\n\n"
        "Take profit / stop loss are USD amounts for the whole bot run.",
        reply_markup=_settings_keyboard(),
    )


async def _send_martingale(chat_id: Any, user: dict) -> None:
    uid = str(user["_id"])
    cfg = await _get_demo_config(uid)
    mg = (cfg or {}).get("martingale") or {}
    enabled = bool(mg.get("enabled"))
    multiplier = mg.get("multiplier", 2)
    max_steps = mg.get("maxSteps", 3)
    await _tg_send(
        chat_id,
        "Martingale settings\n"
        f"Status: {'ON' if enabled else 'OFF'}\n"
        f"Multiplier: x{multiplier}\n"
        f"Max steps: {max_steps}\n\n"
        "When enabled, stake is multiplied after consecutive losses up to max steps.",
        reply_markup=_martingale_keyboard(enabled),
    )


async def _send_live(chat_id: Any) -> None:
    await _tg_send(
        chat_id,
        f"Live funding and live trading are handled on the Secure Rise website:\n{config.tg_messages_base_url}\n\n"
        "This Telegram bot is for account creation and demo practice only.",
        reply_markup=_main_keyboard(),
    )


async def _log_activity(user_id: str, kind: str, message: str, bot_run_id: Optional[str] = None, meta: Optional[dict] = None) -> None:
    try:
        await col(ACTIVITY).insert_one(
            {
                "userId": user_id,
                "botRunId": bot_run_id,
                "kind": kind,
                "message": message,
                "meta": meta or {},
                "createdAt": _now(),
            }
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("activity log failed: %s", exc)


async def _transition_demo(user: dict, transition: str):
    uid = str(user["_id"])
    now = _now()
    if not user.get("demoBotActivated"):
        return False, "Demo bot is not activated for this account.", None

    auto_cfg = await col(AUTO_BOT_CONFIGS).find_one({"userId": uid})
    auto_state = (auto_cfg or {}).get("state") or {}
    if auto_state.get("activeSession") and (auto_state.get("accountMode") or "live") == "demo":
        return False, "An auto bot session is currently running on demo. Disable it first.", None

    rule = TRANSITIONS.get(transition)
    if not rule:
        return False, "Unsupported transition.", None

    prev_cfg = await _get_demo_config(uid)
    set_fields: dict[str, Any] = {
        "status": rule["to"],
        "updatedAt": now,
        "lastHeartbeat": now,
    }
    if transition in ("start", "stop"):
        set_fields["startedAt" if transition == "start" else "stoppedAt"] = now
    if transition == "pause":
        set_fields["pausedAt"] = now
    if transition in ("start", "resume"):
        set_fields["pausedAt"] = None
        if transition == "start":
            set_fields["botRunId"] = str(ObjectId())
            set_fields["martingaleLossStreak"] = 0

    cfg = await col(BOT_CONFIGS).find_one_and_update(
        {"userId": uid, "accountMode": "demo", "status": {"$in": rule["from"]}},
        {
            "$set": set_fields,
            "$setOnInsert": {
                "userId": uid,
                "accountMode": "demo",
                "selectedInstruments": [],
                "stakeAmount": float(config.default_stake),
                "strategyVersion": config.strategy_version,
                "riskLimits": {},
                "createdAt": now,
            },
        },
        upsert=transition == "start",
        return_document=ReturnDocument.AFTER,
    )
    if not cfg:
        existing = await _get_demo_config(uid)
        if not existing and transition != "start":
            return False, "No demo bot configuration found.", None
        return False, f"Cannot {transition}: demo bot is not in a valid state ({(existing or {}).get('status') or 'none'}).", None

    kind_map = {"start": "bot_started", "pause": "bot_paused", "resume": "bot_resumed", "stop": "bot_stopped"}
    message_map = {
        "start": "Demo bot started",
        "pause": "Demo bot paused",
        "resume": "Demo bot resumed",
        "stop": "Demo bot stopped",
    }
    await _log_activity(uid, kind_map[transition], message_map[transition], cfg.get("botRunId"))

    try:
        from report_content import is_authorized_user
        from report_store import ensure_completion_report, ensure_launch_report

        if transition == "start" and cfg.get("botRunId"):
            if is_authorized_user(user):
                await ensure_launch_report(user, cfg)
            prev_run = prev_cfg.get("botRunId") if prev_cfg else None
            if prev_cfg and prev_run and prev_run != str(cfg.get("botRunId")):
                superseded = dict(prev_cfg)
                superseded["stoppedAt"] = now
                await ensure_completion_report(user, superseded, "superseded_by_new_run")
        elif transition == "stop" and cfg.get("botRunId"):
            await ensure_completion_report(user, cfg, "manual")
    except Exception as exc:  # noqa: BLE001
        log.warning("Telegram report enqueue failed after demo %s: %s", transition, exc)

    if transition == "start" and cfg and cfg.get("status") == "active" and cfg.get("botRunId"):
        try:
            await maybe_start_trade_progress(user, cfg)
        except Exception as exc:  # noqa: BLE001
            log.warning("Trade progress start failed: %s", exc)

    return True, None, cfg


async def _activate_demo(user: dict, chat_id: Any) -> None:
    uid = str(user["_id"])
    await col(USERS).update_one({"_id": user["_id"]}, {"$set": {"demoBotActivated": True, "updatedAt": _now()}})
    await _log_activity(uid, "demo_bot_activated", "Demo bot activated via Telegram")
    await _tg_send(chat_id, "Demo bot activated. You can now set stake/TP/SL and start the demo bot.", reply_markup=_demo_keyboard())


async def _reset_demo_balance(user: dict, chat_id: Any) -> None:
    uid = str(user["_id"])
    await col(USERS).update_one(
        {"_id": user["_id"]},
        {"$set": {"demoTradingBalance": DEMO_RESET_BALANCE, "updatedAt": _now()}},
    )
    await _log_activity(uid, "demo_balance_reset", "Demo balance reset via Telegram")
    await _tg_send(chat_id, f"Demo balance reset to {_money(DEMO_RESET_BALANCE)}.", reply_markup=_demo_keyboard())


async def _update_demo_config(
    user: dict,
    *,
    stake_amount: Optional[Decimal] = None,
    risk_updates: Optional[dict] = None,
    martingale_updates: Optional[dict] = None,
) -> Optional[dict]:
    uid = str(user["_id"])
    existing = await _get_demo_config(uid)
    now = _now()
    set_fields: dict[str, Any] = {"updatedAt": now}
    if stake_amount is not None:
        set_fields["stakeAmount"] = float(stake_amount.quantize(Decimal("0.01")))

    risk = dict((existing or {}).get("riskLimits") or {})
    meta: dict[str, Any] = {}
    if stake_amount is not None:
        meta["stakeAmount"] = float(stake_amount.quantize(Decimal("0.01")))
    for key, value in (risk_updates or {}).items():
        if value is None:
            risk.pop(key, None)
            meta[key] = None
        else:
            risk[key] = float(value)
            meta[key] = float(value)
    set_fields["riskLimits"] = risk

    if martingale_updates is not None:
        martingale = dict((existing or {}).get("martingale") or {})
        for key, value in martingale_updates.items():
            if value is None:
                martingale.pop(key, None)
                meta[f"martingale.{key}"] = None
            else:
                martingale[key] = value
                meta[f"martingale.{key}"] = value
        set_fields["martingale"] = martingale

    cfg = await col(BOT_CONFIGS).find_one_and_update(
        {"userId": uid, "accountMode": "demo"},
        {
            "$set": set_fields,
            "$setOnInsert": {
                "userId": uid,
                "accountMode": "demo",
                "status": "stopped",
                "selectedInstruments": [],
                "strategyVersion": config.strategy_version,
                "createdAt": now,
            },
        },
        upsert=True,
        return_document=ReturnDocument.AFTER,
    )
    await _log_activity(uid, "config_updated", "Telegram bot config updated", (cfg or {}).get("botRunId"), meta)
    return cfg


def _parse_positive(text: str) -> Optional[Decimal]:
    try:
        value = Decimal(text.strip())
    except (InvalidOperation, ValueError):
        return None
    if value <= 0:
        return None
    return value


async def _handle_register_state(session: dict, chat_id: Any, text: str) -> None:
    tg_id = session["telegramId"]
    state = session.get("state")
    data = dict(session.get("data") or {})

    if state == "awaiting_register_username":
        username = text.strip()
        if len(username) < 2 or len(username) > 40:
            await _tg_send(chat_id, "Username must be 2-40 characters. Send your username.")
            return
        if await col(USERS).find_one({"username": username}):
            await _tg_send(chat_id, "That username is already taken. Send another username.")
            return
        data["username"] = username
        await _set_state(tg_id, "awaiting_register_email", data)
        await _tg_send(chat_id, "Username accepted.\n\nNow send your email address.")
        return

    if state == "awaiting_register_email":
        email = text.strip().lower()
        if not EMAIL_RE.match(email):
            await _tg_send(chat_id, "Please send a valid email address.")
            return
        if await col(USERS).find_one(_email_taken_query(email)):
            await _set_state(tg_id, "idle", {})
            await _tg_send(chat_id, "An account with this email already exists. Use /login.", reply_markup=_auth_keyboard())
            return
        data["email"] = email
        await _set_state(tg_id, "awaiting_register_password", data)
        await _tg_send(chat_id, "Account email accepted.\n\nNow send a password (minimum 6 characters).")
        return

    if state == "awaiting_register_password":
        if len(text.strip()) < 6:
            await _tg_send(chat_id, "Password must be at least 6 characters. Send a longer password.")
            return
        password_hash = await _hash_password(text.strip())
        if not password_hash:
            await _set_state(tg_id, "idle", {})
            await _tg_send(chat_id, "Password hashing is unavailable right now. Please try again later.")
            return
        data["passwordHash"] = password_hash
        await _set_state(tg_id, "awaiting_register_confirm", data)
        await _tg_send(chat_id, "Password accepted.\n\nSend the same password again to confirm.")
        return

    if state == "awaiting_register_confirm":
        stored_hash = data.get("passwordHash")
        if not stored_hash:
            await _set_state(tg_id, "idle", {})
            await _tg_send(chat_id, "Registration session expired. Send /register to start again.")
            return
        if not await _verify_password(text.strip(), stored_hash):
            data.pop("passwordHash", None)
            await _set_state(tg_id, "awaiting_register_password", data)
            await _tg_send(chat_id, "Passwords do not match. Send your password again.")
            return
        username = data.get("username")
        email = data.get("email")
        user, error = await _create_user(username, email, stored_hash, session)
        if error or not user:
            await _set_state(tg_id, "idle", {})
            await _tg_send(chat_id, error or "Could not create account.", reply_markup=_auth_keyboard())
            return
        await col(SESSIONS).update_one(
            {"telegramId": tg_id},
            {"$set": {"userId": str(user["_id"]), "state": "idle", "data": {}, "updatedAt": _now()}},
        )
        await _tg_send(
            chat_id,
            f"Account created successfully as {user.get('username')}.\n\nYou can login on the website with your email and password.\n\nDemo bot is not activated yet — open Demo Trading to activate it.",
            reply_markup=_main_keyboard(),
        )
        return


async def _handle_login_state(session: dict, chat_id: Any, text: str) -> None:
    tg_id = session["telegramId"]
    state = session.get("state")
    data = dict(session.get("data") or {})

    if state == "awaiting_login_email":
        email = text.strip().lower()
        if not EMAIL_RE.match(email):
            await _tg_send(chat_id, "Please send a valid email address.")
            return
        if not await col(USERS).find_one(_email_taken_query(email)):
            await _set_state(tg_id, "idle", {})
            await _tg_send(chat_id, "No account found for that email. Use /register to create one.", reply_markup=_auth_keyboard())
            return
        data["email"] = email
        await _set_state(tg_id, "awaiting_login_password", data)
        await _tg_send(chat_id, "Email found.\n\nNow send your password.")
        return

    if state == "awaiting_login_password":
        email = data.get("email")
        user, error = await _login_user(email, text.strip(), session)
        if error or not user:
            await _set_state(tg_id, "idle", {})
            await _tg_send(chat_id, error or "Login failed.", reply_markup=_auth_keyboard())
            return
        await col(SESSIONS).update_one(
            {"telegramId": tg_id},
            {"$set": {"userId": str(user["_id"]), "state": "idle", "data": {}, "updatedAt": _now()}},
        )
        await _tg_send(chat_id, "Login successful.", reply_markup=_main_keyboard())
        await _send_main_menu(chat_id, await _get_session(tg_id) or session)
        return


async def _handle_settings_state(session: dict, chat_id: Any, text: str) -> None:
    user = await _require_user(session, chat_id)
    if not user:
        await _set_state(session["telegramId"], "idle", {})
        return
    state = session.get("state")
    tg_id = session["telegramId"]
    lowered = text.strip().lower()

    if state == "awaiting_settings_stake":
        if lowered in ("cancel", "/cancel"):
            await _set_state(tg_id, "idle", {})
            await _send_demo_menu(chat_id, user)
            return
        value = _parse_positive(text)
        if value is None:
            await _tg_send(chat_id, "Stake must be a positive number. Send the stake amount or /cancel.")
            return
        await _update_demo_config(user, stake_amount=value)
        await _set_state(tg_id, "idle", {})
        await _tg_send(chat_id, f"Stake updated to {_money(value)}.", reply_markup=_demo_keyboard())
        return

    if state == "awaiting_demo_balance":
        if lowered in ("cancel", "/cancel"):
            await _set_state(tg_id, "idle", {})
            await _send_demo_menu(chat_id, user)
            return
        if lowered == "reset":
            await col(USERS).update_one(
                {"_id": user["_id"]},
                {"$set": {"demoTradingBalance": DEMO_RESET_BALANCE, "updatedAt": _now()}},
            )
            await _log_activity(str(user["_id"]), "demo_balance_reset", "Demo balance reset via Telegram")
            await _set_state(tg_id, "idle", {})
            await _tg_send(chat_id, f"Demo balance reset to {_money(DEMO_RESET_BALANCE)}.", reply_markup=_demo_keyboard())
            return
        value = _parse_positive(text)
        if value is None:
            await _tg_send(chat_id, "Demo balance must be a positive USD amount, 'reset' for 10,000, or /cancel.")
            return
        amount = float(value.quantize(Decimal("0.01")))
        await col(USERS).update_one(
            {"_id": user["_id"]},
            {"$set": {"demoTradingBalance": amount, "updatedAt": _now()}},
        )
        await _log_activity(str(user["_id"]), "demo_balance_updated", f"Demo balance set to {_money(amount)} via Telegram")
        await _set_state(tg_id, "idle", {})
        await _tg_send(chat_id, f"Demo balance updated to {_money(amount)}.", reply_markup=_demo_keyboard())
        return

    if state in ("awaiting_settings_tp", "awaiting_settings_sl"):
        field = "takeProfit" if state == "awaiting_settings_tp" else "stopLoss"
        label = "Take profit" if field == "takeProfit" else "Stop loss"
        if lowered in ("cancel", "/cancel", "skip"):
            await _set_state(tg_id, "idle", {})
            await _send_demo_menu(chat_id, user)
            return
        if lowered in ("clear", "none", "disabled"):
            await _update_demo_config(user, risk_updates={field: None})
            await _set_state(tg_id, "idle", {})
            await _tg_send(chat_id, f"{label} cleared.", reply_markup=_demo_keyboard())
            return
        value = _parse_positive(text)
        if value is None:
            await _tg_send(chat_id, f"{label} must be a positive USD amount, 'clear', or /cancel.")
            return
        await _update_demo_config(user, risk_updates={field: value})
        await _set_state(tg_id, "idle", {})
        await _tg_send(chat_id, f"{label} updated to {_money(value)}.", reply_markup=_demo_keyboard())
        return

    if state == "awaiting_martingale_multiplier":
        if lowered in ("cancel", "/cancel", "skip"):
            await _set_state(tg_id, "idle", {})
            await _send_martingale(chat_id, user)
            return
        if lowered in ("clear", "none", "disabled"):
            cfg = await _update_demo_config(user, martingale_updates={"multiplier": None})
            enabled = bool(((cfg or {}).get("martingale") or {}).get("enabled"))
            await _set_state(tg_id, "idle", {})
            await _tg_send(chat_id, "Martingale multiplier cleared (default x2 will be used).", reply_markup=_martingale_keyboard(enabled))
            return
        value = _parse_positive(text)
        if value is None:
            await _tg_send(chat_id, "Multiplier must be a positive number (example: 2 or 1.5), 'clear', or /cancel.")
            return
        cfg = await _update_demo_config(user, martingale_updates={"multiplier": float(value)})
        enabled = bool(((cfg or {}).get("martingale") or {}).get("enabled"))
        await _set_state(tg_id, "idle", {})
        await _tg_send(chat_id, f"Martingale multiplier updated to x{float(value):g}.", reply_markup=_martingale_keyboard(enabled))
        return

    if state == "awaiting_martingale_steps":
        if lowered in ("cancel", "/cancel", "skip"):
            await _set_state(tg_id, "idle", {})
            await _send_martingale(chat_id, user)
            return
        if lowered in ("clear", "none", "disabled"):
            cfg = await _update_demo_config(user, martingale_updates={"maxSteps": None})
            enabled = bool(((cfg or {}).get("martingale") or {}).get("enabled"))
            await _set_state(tg_id, "idle", {})
            await _tg_send(chat_id, "Martingale max steps cleared (default 3 will be used).", reply_markup=_martingale_keyboard(enabled))
            return
        try:
            steps = int(text.strip())
        except Exception:  # noqa: BLE001
            steps = 0
        if steps < 1 or steps > 20:
            await _tg_send(chat_id, "Max steps must be a whole number from 1 to 20, 'clear', or /cancel.")
            return
        cfg = await _update_demo_config(user, martingale_updates={"maxSteps": steps})
        enabled = bool(((cfg or {}).get("martingale") or {}).get("enabled"))
        await _set_state(tg_id, "idle", {})
        await _tg_send(chat_id, f"Martingale max steps updated to {steps}.", reply_markup=_martingale_keyboard(enabled))
        return


async def _handle_state_input(session: dict, chat_id: Any, text: str) -> None:
    state = session.get("state")
    if state in ("awaiting_register_username", "awaiting_register_email", "awaiting_register_password", "awaiting_register_confirm"):
        await _handle_register_state(session, chat_id, text)
    elif state in ("awaiting_login_email", "awaiting_login_password"):
        await _handle_login_state(session, chat_id, text)
    elif state in (
        "awaiting_settings_stake",
        "awaiting_settings_tp",
        "awaiting_settings_sl",
        "awaiting_demo_balance",
        "awaiting_martingale_multiplier",
        "awaiting_martingale_steps",
    ):
        await _handle_settings_state(session, chat_id, text)
    else:
        await _set_state(session["telegramId"], "idle", {})
        await _send_main_menu(chat_id, session)


async def _handle_command(session: dict, chat_id: Any, text: str) -> None:
    tg_id = session["telegramId"]
    parts = text.strip().split()
    command = (parts[0] if parts else "").lower().split("@", 1)[0]

    if command in ("/start", "/menu"):
        if not await _require_channel(session, chat_id):
            return
        await _send_main_menu(chat_id, session)
        return
    if command == "/help":
        await _tg_send(
            chat_id,
            "Commands\n"
            "/start - main menu\n"
            "/register - create account\n"
            "/login - login\n"
            "/logout - logout\n"
            "/demo - demo trading menu\n"
            "/trade - bot controls\n"
            "/settings - stake, take profit, stop loss\n"
            "/activate_demo - activate demo bot\n"
            "/reset_demo - reset demo balance\n"
            "/balance - balances\n"
            "/status - bot status\n"
            "/live - website link for live trading\n"
            "/forgot - reset password on website\n"
            "/support - contact support\n"
            "/help - this message\n\n"
            "You must join our channel before using trading features.",
            reply_markup=_main_keyboard(),
        )
        return
    if command in ("/support", "/contact"):
        await _send_support(chat_id)
        return
    if command == "/forgot":
        await _send_forgot(chat_id)
        return

    public_commands = {"/help", "/support", "/contact", "/logout", "/forgot"}
    if command not in public_commands and not await _require_channel(session, chat_id):
        return

    if command == "/register":
        await _set_state(tg_id, "awaiting_register_username", {})
        await _tg_send(chat_id, "Let's create your Secure Rise account.\n\nSend your username (2-40 characters).")
        return
    if command == "/login":
        await _set_state(tg_id, "awaiting_login_email", {})
        await _tg_send(chat_id, "Login to Secure Rise.\n\nSend your account email.")
        return
    if command == "/logout":
        await col(SESSIONS).update_one(
            {"telegramId": tg_id},
            {"$set": {"userId": None, "state": "idle", "data": {}, "updatedAt": _now()}},
        )
        await _tg_send(chat_id, "Logged out.", reply_markup=_auth_keyboard())
        return

    user = await _require_user(session, chat_id)
    if not user:
        return

    if command == "/demo" or command == "/trade":
        await _send_demo_menu(chat_id, user)
        return
    if command == "/settings":
        await _send_settings(chat_id, user)
        return
    if command == "/activate_demo":
        await _activate_demo(user, chat_id)
        return
    if command == "/reset_demo":
        await _reset_demo_balance(user, chat_id)
        return
    if command == "/balance":
        await _send_balance(chat_id, user)
        return
    if command == "/status":
        await _send_status(chat_id, user)
        return
    if command == "/live":
        await _send_live(chat_id)
        return

    await _tg_send(chat_id, "Unknown command. Send /help for the list.", reply_markup=_main_keyboard())


async def _handle_callback(session: dict, cq: dict, chat_id: Any) -> Optional[str]:
    data = str(cq.get("data") or "")
    tg_id = session["telegramId"]

    if data == "channel:recheck":
        if await _channel_member_ok(tg_id):
            await _set_state(tg_id, "idle", {})
            await _send_main_menu(chat_id, session)
        else:
            await _tg_send(
                chat_id,
                "You're not in the channel yet. Join first, then tap Check Again.",
                reply_markup=_join_keyboard(),
            )
        return None
    if data == "menu:support":
        await _send_support(chat_id)
        return None
    if data == "menu:forgot":
        await _send_forgot(chat_id)
        return None

    public_callbacks = {"menu:main", "menu:live", "menu:logout", "menu:support", "menu:forgot", "channel:recheck"}
    if data not in public_callbacks and not await _require_channel(session, chat_id):
        return None

    if data == "auth:register":
        await _set_state(tg_id, "awaiting_register_username", {})
        await _tg_send(chat_id, "Let's create your Secure Rise account.\n\nSend your username (2-40 characters).")
        return None
    if data == "auth:login":
        await _set_state(tg_id, "awaiting_login_email", {})
        await _tg_send(chat_id, "Login to Secure Rise.\n\nSend your account email.")
        return None
    if data == "menu:main":
        await _send_main_menu(chat_id, session)
        return None
    if data == "menu:live":
        await _send_live(chat_id)
        return None
    if data == "menu:logout":
        await col(SESSIONS).update_one(
            {"telegramId": tg_id},
            {"$set": {"userId": None, "state": "idle", "data": {}, "updatedAt": _now()}},
        )
        await _tg_send(chat_id, "Logged out.", reply_markup=_auth_keyboard())
        return None

    user = await _require_user(session, chat_id)
    if not user:
        return "Please login first."

    if data == "menu:demo":
        await _send_demo_menu(chat_id, user)
        return None
    if data == "menu:balance":
        await _send_balance(chat_id, user)
        return None
    if data == "menu:status":
        await _send_status(chat_id, user)
        return None
    if data == "demo:activate":
        await _activate_demo(user, chat_id)
        return None
    if data == "demo:reset":
        await _reset_demo_balance(user, chat_id)
        return None
    if data == "demo:balance_edit":
        await _set_state(tg_id, "awaiting_demo_balance", {})
        await _tg_send(chat_id, "Send the new demo balance in USD (example: 5000), 'reset' for 10,000, or /cancel.")
        return None
    if data == "demo:settings":
        await _send_settings(chat_id, user)
        return None
    if data == "set:cancel":
        await _set_state(tg_id, "idle", {})
        await _send_demo_menu(chat_id, user)
        return None
    if data == "set:stake":
        await _set_state(tg_id, "awaiting_settings_stake", {})
        await _tg_send(chat_id, "Send the stake amount in USD (example: 1 or 2.50).\n\nSend /cancel to abort.")
        return None
    if data == "set:tp":
        await _set_state(tg_id, "awaiting_settings_tp", {})
        await _tg_send(chat_id, "Send the take profit amount in USD for the whole run, 'clear' to disable, or /cancel.")
        return None
    if data == "set:sl":
        await _set_state(tg_id, "awaiting_settings_sl", {})
        await _tg_send(chat_id, "Send the stop loss amount in USD for the whole run, 'clear' to disable, or /cancel.")
        return None

    if data == "mg:menu":
        await _send_martingale(chat_id, user)
        return None
    if data == "mg:back":
        await _send_settings(chat_id, user)
        return None
    if data == "mg:toggle":
        cfg = await _get_demo_config(str(user["_id"]))
        mg = (cfg or {}).get("martingale") or {}
        enabled = bool(mg.get("enabled"))
        updates: dict[str, Any] = {"enabled": not enabled}
        if not enabled:
            if mg.get("multiplier") is None:
                updates["multiplier"] = 2
            if mg.get("maxSteps") is None:
                updates["maxSteps"] = 3
        await _update_demo_config(user, martingale_updates=updates)
        await _tg_send(chat_id, f"Martingale {'enabled' if not enabled else 'disabled'}.", reply_markup=_martingale_keyboard(not enabled))
        return None
    if data == "mg:multiplier":
        await _set_state(tg_id, "awaiting_martingale_multiplier", {})
        await _tg_send(chat_id, "Send the martingale multiplier (example: 2 or 1.5), 'clear' for default x2, or /cancel.")
        return None
    if data == "mg:steps":
        await _set_state(tg_id, "awaiting_martingale_steps", {})
        await _tg_send(chat_id, "Send martingale max steps (1-20), 'clear' for default 3, or /cancel.")
        return None

    if data.startswith("bot:"):
        transition = data.split(":", 1)[1]
        ok, error, cfg = await _transition_demo(user, transition)
        if not ok:
            return error or f"Could not {transition} demo bot."
        label = transition
        await _tg_send(chat_id, f"Demo bot {label} request processed. Status: {(cfg or {}).get('status')}.", reply_markup=_demo_keyboard())
        return None

    return "Unknown action."


async def _handle_update(update: dict) -> None:
    if "message" in update:
        message = update.get("message") or {}
        text = (message.get("text") or "").strip()
        from_user = message.get("from") or {}
        chat = message.get("chat") or {}
        tg_id = str(from_user.get("id") or "")
        chat_id = chat.get("id")
        message_id = message.get("message_id")
        if not tg_id or chat_id is None or not text:
            return
        session = await _upsert_session(
            tg_id,
            chat_id,
            username=from_user.get("username"),
            first_name=from_user.get("first_name"),
        )
        state = session.get("state")
        if text.startswith("/") and state not in (None, "idle"):
            await _set_state(tg_id, "idle", {})
            session = await _get_session(tg_id) or session
            state = "idle"
        try:
            if state not in (None, "idle") and not text.startswith("/"):
                await _handle_state_input(session, chat_id, text)
            else:
                await _handle_command(session, chat_id, text)
        finally:
            if message_id is not None:
                try:
                    await delete_message(chat_id, message_id)
                except Exception:  # noqa: BLE001
                    pass
        return

    if "callback_query" in update:
        cq = update.get("callback_query") or {}
        from_user = cq.get("from") or {}
        message = cq.get("message") or {}
        chat = message.get("chat") or {}
        tg_id = str(from_user.get("id") or "")
        chat_id = chat.get("id")
        cq_id = cq.get("id")
        if not tg_id or chat_id is None:
            return
        session = await _upsert_session(
            tg_id,
            chat_id,
            username=from_user.get("username"),
            first_name=from_user.get("first_name"),
        )
        error: Optional[str] = None
        try:
            error = await _handle_callback(session, cq, chat_id)
        except Exception as exc:  # noqa: BLE001
            log.exception("Telegram callback failed: %s", exc)
            error = "Something went wrong. Please try again."
        try:
            await answer_callback_query(cq_id, text=error, show_alert=bool(error))
        except Exception as exc:  # noqa: BLE001
            log.warning("answerCallbackQuery failed: %s", exc)


async def _load_offset() -> int:
    try:
        doc = await col(MARKET_STATUS).find_one({"key": "tg_interactive"})
        return int((doc or {}).get("updateOffset") or 0)
    except Exception:  # noqa: BLE001
        return 0


async def _save_offset(offset: int) -> None:
    try:
        await col(MARKET_STATUS).update_one(
            {"key": "tg_interactive"},
            {"$set": {"updateOffset": offset, "updatedAt": _now()}},
            upsert=True,
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("Failed to save telegram update offset: %s", exc)


async def interactive_bot_loop() -> None:
    """Long-polling loop for the interactive bot. Never crashes the worker."""
    if not config.telegram_bot_token:
        log.warning("TG_INTERACTIVE_ENABLED is on but TELEGRAM_BOT_TOKEN is missing")
        while True:
            await asyncio.sleep(60)

    poll_timeout = max(5, min(50, int(getattr(config, "tg_interactive_poll_timeout", 25) or 25)))
    offset = await _load_offset()
    log.info("Telegram interactive bot polling started")

    while True:
        try:
            updates = await get_updates(offset=offset or None, timeout=poll_timeout)
            for update in updates:
                update_id = update.get("update_id")
                try:
                    await _handle_update(update)
                except Exception as exc:  # noqa: BLE001
                    log.exception("Telegram update handling failed: %s", exc)
                if update_id is not None:
                    offset = int(update_id) + 1
                    await _save_offset(offset)
        except TelegramRateLimitError as exc:
            wait = exc.retry_after if exc.retry_after and exc.retry_after > 0 else 5.0
            log.warning("Telegram rate limited; sleeping %.1fs", wait)
            await asyncio.sleep(wait)
        except TelegramAPIError as exc:
            message = str(exc).lower()
            if "conflict" in message or "terminated by other" in message:
                log.warning("Telegram getUpdates conflict (webhook/another poller active); sleeping 30s")
                await asyncio.sleep(30)
            else:
                log.warning("Telegram API error: %s", exc)
                await asyncio.sleep(5)
        except TelegramUncertainError as exc:
            log.warning("Telegram request uncertain: %s", exc)
            await asyncio.sleep(5)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            log.exception("Telegram interactive loop failed: %s", exc)
            await asyncio.sleep(5)
