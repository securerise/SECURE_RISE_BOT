"""Live Telegram progress updates for Telegram-started demo bot runs.

The trading engine still owns all trading logic. This module only watches
bot_configs/bot_transactions and edits one Telegram message with P/L progress.
The message is deleted by user_report_delivery.py after the final report image
is sent to the user.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Optional

from bson import ObjectId

from config import config
from database import col
from logging_config import get_logger
from telegram_client import (
    TelegramAPIError,
    delete_message,
    edit_message_text,
    send_message as tg_send_message,
)

log = get_logger("tg_trade_progress")

PROGRESS = "tg_trade_progress"
BOT_CONFIGS = "bot_configs"
TRANSACTIONS = "bot_transactions"
USERS = "users"
BAR_WIDTH = 16


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _money(value: Any) -> str:
    try:
        return f"${float(value or 0):,.2f}"
    except Exception:  # noqa: BLE001
        return "$0.00"


def _signed_money(value: Any) -> str:
    try:
        amount = float(value or 0)
    except Exception:  # noqa: BLE001
        amount = 0.0
    return f"{'+' if amount >= 0 else '-'}${abs(amount):,.2f}"


def _kb(status: str) -> dict[str, Any]:
    if status == "paused":
        rows = [[("Resume Bot", "bot:resume"), ("Stop Bot", "bot:stop")], [("Status", "menu:status")]]
    elif status == "finalizing":
        rows = [[("Status", "menu:status")]]
    else:
        rows = [[("Pause Bot", "bot:pause"), ("Stop Bot", "bot:stop")], [("Status", "menu:status")]]
    return {"inline_keyboard": [[{"text": text, "callback_data": data} for text, data in row] for row in rows]}


def _bar(percent: float, label: str) -> str:
    pct = max(0.0, min(100.0, float(percent or 0)))
    filled = int(round(pct / 100 * BAR_WIDTH))
    bar = "█" * filled + "░" * (BAR_WIDTH - filled)
    return f"[{bar}] {pct:.0f}% {label}"


def _fmt_time(value: datetime) -> str:
    return value.strftime("%H:%M:%S")


async def _session_metrics(user_id: str, bot_run_id: str, account_mode: str, user: Optional[dict]) -> dict[str, Any]:
    settled = await col(TRANSACTIONS).find(
        {"userId": user_id, "accountType": account_mode, "botRunId": bot_run_id, "status": "settled"},
        {"profitLoss": 1, "outcome": 1, "stake": 1, "stakeDecimal": 1},
    ).to_list(length=None)
    net = Decimal("0")
    wins = 0
    losses = 0
    total_staked = Decimal("0")
    for tx in settled:
        net += Decimal(str(tx.get("profitLoss") or 0))
        if tx.get("outcome") == "won":
            wins += 1
        elif tx.get("outcome") == "lost":
            losses += 1
        stake = tx.get("stake") or tx.get("stakeDecimal")
        if stake is not None:
            total_staked += Decimal(str(stake))
    open_count = await col(TRANSACTIONS).count_documents(
        {"userId": user_id, "accountType": account_mode, "botRunId": bot_run_id, "status": "open"}
    )
    field = "liveTradingBalance" if account_mode == "live" else "demoTradingBalance"
    current_balance = (user or {}).get(field)
    return {
        "settled": len(settled),
        "wins": wins,
        "losses": losses,
        "open": open_count,
        "net": net,
        "totalStaked": total_staked,
        "winRate": (wins / len(settled) * 100) if settled else 0.0,
        "currentBalance": current_balance,
    }


def _cfg_number(cfg: Optional[dict], *paths: str) -> Any:
    cur: Any = cfg or {}
    for path in paths:
        if isinstance(cur, dict) and path in cur:
            cur = cur[path]
        else:
            return None
    return cur


def _render_progress(
    *,
    status: str,
    progress: dict,
    cfg: Optional[dict],
    metrics: dict,
) -> str:
    stake = _cfg_number(cfg, "stakeAmount") or progress.get("stakeAmount") or config.default_stake
    risk = (cfg or {}).get("riskLimits") or progress.get("riskLimits") or {}
    tp = risk.get("takeProfit")
    sl = risk.get("stopLoss")
    mg = (cfg or {}).get("martingale") or progress.get("martingale") or {}
    mg_on = bool(mg.get("enabled"))
    mg_text = f"on x{mg.get('multiplier', 2)} (max {mg.get('maxSteps', 3)})" if mg_on else "off"

    net = metrics.get("net") or Decimal("0")
    net_float = float(net)
    bars: list[str] = []
    if tp is not None and net_float > 0:
        bars.append(_bar(net_float / float(tp) * 100, "to TP"))
    if sl is not None and net_float < 0:
        bars.append(_bar(abs(net_float) / float(sl) * 100, "to SL"))
    if not bars:
        if metrics.get("settled"):
            bars.append(_bar(metrics.get("winRate") or 0, "win rate"))
        else:
            bars.append(_bar(0, "waiting for first trade"))

    title = {
        "active": "DEMO BOT — TRADING",
        "paused": "DEMO BOT — PAUSED",
        "finalizing": "DEMO BOT — FINISHING",
    }.get(status, "DEMO BOT")
    wait_line = {
        "active": "Please wait for the final result.",
        "paused": "Bot is paused. Resume or stop from the buttons.",
        "finalizing": "Trading finished. Final report image is being prepared — this message will be removed when it arrives.",
    }.get(status, "")

    return (
        f"{title}\n{wait_line}\n\n"
        f"Stake: {_money(stake)} | TP: {_money(tp) if tp is not None else 'disabled'} | SL: {_money(sl) if sl is not None else 'disabled'}\n"
        f"Martingale: {mg_text}\n"
        f"Realized P/L: {_signed_money(net_float)} | Demo balance: {_money(metrics.get('currentBalance'))}\n"
        f"Trades: {metrics.get('settled', 0)} settled / {metrics.get('open', 0)} open | Win rate: {metrics.get('winRate') or 0:.1f}%\n"
        f"{bars[0]}\n"
        + (f"{bars[1]}\n" if len(bars) > 1 else "")
        + f"Updated {_fmt_time(_now())}"
    )


async def maybe_start_trade_progress(user: dict, cfg: dict) -> Optional[dict]:
    """Create/send the live progress message for a Telegram-started demo run."""
    if (cfg.get("accountMode") or "demo") != "demo" or cfg.get("status") != "active" or not cfg.get("botRunId"):
        return None
    chat_id = user.get("telegramChatId") or user.get("telegramId")
    if not chat_id:
        return None
    user_id = str(user.get("_id") or "")
    bot_run_id = str(cfg.get("botRunId"))
    if not user_id or not bot_run_id:
        return None

    key = f"{user_id}:demo:{bot_run_id}"
    existing = await col(PROGRESS).find_one({"key": key})
    if existing:
        return existing

    risk = cfg.get("riskLimits") or {}
    mg = cfg.get("martingale") or {}
    progress = {
        "key": key,
        "userId": user_id,
        "accountMode": "demo",
        "botRunId": bot_run_id,
        "chatId": chat_id,
        "messageId": None,
        "status": "active",
        "stakeAmount": cfg.get("stakeAmount") or float(config.default_stake),
        "riskLimits": {"takeProfit": risk.get("takeProfit"), "stopLoss": risk.get("stopLoss")},
        "martingale": {"enabled": bool(mg.get("enabled")), "multiplier": mg.get("multiplier", 2), "maxSteps": mg.get("maxSteps", 3)},
        "startingBalance": user.get("demoTradingBalance"),
        "createdAt": _now(),
        "updatedAt": _now(),
        "lastEditAt": None,
    }

    metrics = await _session_metrics(user_id, bot_run_id, "demo", user)
    text = _render_progress(status="active", progress=progress, cfg=cfg, metrics=metrics)
    try:
        result = await tg_send_message(chat_id, text, reply_markup=_kb("active"))
    except Exception as exc:  # noqa: BLE001
        log.warning("Failed to send trade progress message: %s", exc)
        return None
    message_id = result.get("message_id") if isinstance(result, dict) else None
    progress["messageId"] = message_id
    created_at = progress.pop("createdAt")
    await col(PROGRESS).update_one({"key": key}, {"$set": progress, "$setOnInsert": {"createdAt": created_at}}, upsert=True)
    return progress


async def _safe_edit(progress: dict, text: str, status: str) -> bool:
    chat_id = progress.get("chatId")
    message_id = progress.get("messageId")
    if not chat_id or not message_id:
        return False
    try:
        await edit_message_text(chat_id, message_id, text, reply_markup=_kb(status))
        return True
    except TelegramAPIError as exc:
        if "not modified" in str(exc).lower():
            return True
        log.warning("Trade progress edit failed for %s: %s", progress.get("key"), exc)
        return False
    except Exception as exc:  # noqa: BLE001
        log.warning("Trade progress edit failed for %s: %s", progress.get("key"), exc)
        return False


async def _update_progress(doc: dict) -> None:
    user_id = doc.get("userId")
    account_mode = doc.get("accountMode") or "demo"
    bot_run_id = doc.get("botRunId")
    try:
        user_oid = ObjectId(str(user_id))
    except Exception:
        user_oid = None
    user = await col(USERS).find_one({"_id": user_oid}) if user_oid else None
    cfg = await col(BOT_CONFIGS).find_one({"userId": user_id, "accountMode": account_mode}) if user_id else None
    cfg_status = (cfg or {}).get("status") or "stopped"

    if not user:
        await complete_trade_progress(user_id, account_mode, bot_run_id, delete=True)
        return

    metrics = await _session_metrics(str(user_id), str(bot_run_id), account_mode, user)

    if cfg_status == "active":
        new_status = "active"
    elif cfg_status == "paused":
        new_status = "paused"
    else:
        new_status = "finalizing"

    # Paused/finalizing are one-shot UI states; active keeps updating every cycle.
    if doc.get("status") == new_status and new_status != "active":
        return

    text = _render_progress(status=new_status, progress=doc, cfg=cfg, metrics=metrics)
    edited = await _safe_edit(doc, text, new_status)
    await col(PROGRESS).update_one(
        {"_id": doc["_id"]},
        {
            "$set": {
                "status": new_status,
                "cfgStatus": cfg_status,
                "lastEditAt": _now() if edited else doc.get("lastEditAt"),
                "updatedAt": _now(),
            }
        },
    )


async def complete_trade_progress(user_id: Any, account_mode: str, bot_run_id: Any, *, delete: bool = True) -> bool:
    """Mark progress done and delete the Telegram progress message."""
    try:
        doc = await col(PROGRESS).find_one(
            {"userId": str(user_id), "accountMode": account_mode, "botRunId": str(bot_run_id), "status": {"$ne": "done"}}
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("Progress lookup failed: %s", exc)
        return False
    if not doc:
        return False
    deleted = False
    if delete and doc.get("chatId") and doc.get("messageId"):
        try:
            deleted = await delete_message(doc["chatId"], doc["messageId"])
        except Exception as exc:  # noqa: BLE001
            log.warning("Progress message delete failed: %s", exc)
    await col(PROGRESS).update_one(
        {"_id": doc["_id"]},
        {"$set": {"status": "done", "deletedAt": _now(), "updatedAt": _now(), "deleteError": None if deleted else "delete_failed"}},
    )
    return deleted


async def trade_progress_loop() -> None:
    """Edit live progress messages. Never crashes the worker."""
    while True:
        try:
            docs = await col(PROGRESS).find({"status": {"$in": ["active", "paused"]}}).sort("updatedAt", 1).limit(25).to_list(length=25)
            for doc in docs:
                try:
                    await _update_progress(doc)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    log.exception("Trade progress update failed for %s: %s", doc.get("key"), exc)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            log.exception("Trade progress loop failed: %s", exc)
        await asyncio.sleep(max(1.0, float(getattr(config, "tg_progress_interval_sec", 5.0) or 5.0)))
