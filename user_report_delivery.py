"""Deliver generated demo completion report images to users' Telegram chats.

Runs separately from report_engine.py: report_engine stores approved images in
GridFS for the dashboard library; this worker sends the same image to the
user's private Telegram chat when the user has linked a Telegram account.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from typing import Any, Optional

from bson import ObjectId

from config import config
from database import col
from logging_config import get_logger
from report_store import load_report_image
from tg_trade_progress import complete_trade_progress
from telegram_sender import (
    TelegramAPIError,
    TelegramRateLimitError,
    TelegramUncertainError,
    send_photo,
)

log = get_logger("user_report_delivery")

REPORTS = "telegram_reports"
USERS = "users"
LOOKBACK_DAYS = 7


def _now() -> datetime:
    return datetime.now(timezone.utc)


async def _load_user(user_id: Any) -> Optional[dict]:
    try:
        oid = user_id if isinstance(user_id, ObjectId) else ObjectId(str(user_id))
    except Exception:
        return None
    return await col(USERS).find_one({"_id": oid})


async def _claimable_reports(limit: int) -> list[dict]:
    now = _now()
    return await col(REPORTS).find(
        {
            "reportType": "completion",
            "audience": "user",
            "status": "user_ready",
            "imageGenerationStatus": "stored",
            "image.fileId": {"$exists": True, "$ne": None},
            "createdAt": {"$gte": now - timedelta(days=LOOKBACK_DAYS)},
            "$or": [
                {"telegramDeliveryStatus": {"$exists": False}},
                {"telegramDeliveryStatus": None},
                {"telegramDeliveryStatus": "not_sent"},
                {"telegramDeliveryStatus": "user_retry_scheduled", "nextAttemptAt": {"$lte": now}},
            ],
        }
    ).sort("createdAt", 1).limit(limit).to_list(length=limit)


async def _mark(report_id: Any, **fields) -> None:
    await col(REPORTS).update_one({"_id": report_id}, {"$set": {**fields, "updatedAt": _now()}})


async def _deliver(report: dict) -> str:
    user = await _load_user(report.get("userId"))
    if not user:
        await _mark(report["_id"], telegramDeliveryStatus="user_failed", telegramDeliveryError="User not found")
        return "failed"

    chat_id = user.get("telegramChatId") or user.get("telegramId")
    if not chat_id:
        await _mark(report["_id"], telegramDeliveryStatus="user_no_chat", telegramDeliveryError="User has no linked Telegram chat")
        return "no_chat"

    image = report.get("image") or {}
    file_id = image.get("fileId")
    if not file_id:
        await _mark(report["_id"], telegramDeliveryStatus="user_failed", telegramDeliveryError="Report image missing")
        return "failed"

    try:
        image_bytes = await load_report_image(file_id)
    except Exception as exc:  # noqa: BLE001
        await _mark(report["_id"], telegramDeliveryStatus="user_failed", telegramDeliveryError=f"Image load failed: {exc}")
        return "failed"

    caption = (report.get("caption") or "Your Secure Rise demo trading report.")[:1024]
    try:
        result = await asyncio.to_thread(send_photo, str(chat_id), image_bytes, caption)
    except TelegramRateLimitError as exc:
        retry_after = exc.retry_after if exc.retry_after and exc.retry_after > 0 else 60.0
        await _mark(
            report["_id"],
            telegramDeliveryStatus="user_retry_scheduled",
            telegramDeliveryError=str(exc)[:500],
            nextAttemptAt=_now() + timedelta(seconds=retry_after),
        )
        return "retry"
    except TelegramUncertainError as exc:
        await _mark(report["_id"], telegramDeliveryStatus="user_uncertain", telegramDeliveryError=str(exc)[:500])
        return "uncertain"
    except TelegramAPIError as exc:
        await _mark(report["_id"], telegramDeliveryStatus="user_failed", telegramDeliveryError=str(exc)[:500])
        return "failed"
    except Exception as exc:  # noqa: BLE001
        log.exception("Unexpected user report delivery failure for %s", report.get("reportKey"))
        await _mark(report["_id"], telegramDeliveryStatus="user_failed", telegramDeliveryError=str(exc)[:500])
        return "failed"

    message_id = result.get("message_id") if isinstance(result, dict) else None
    chat = result.get("chat") if isinstance(result, dict) and isinstance(result.get("chat"), dict) else {}
    try:
        await complete_trade_progress(report.get("userId"), report.get("accountMode") or "demo", report.get("botRunId"))
    except Exception as exc:  # noqa: BLE001
        log.warning("Trade progress cleanup failed for report %s: %s", report.get("reportKey"), exc)
    await _mark(
        report["_id"],
        telegramChatId=str(chat.get("id") or chat_id),
        telegramMessageId=message_id,
        telegramSentAt=_now(),
        telegramDeliveryStatus="user_delivered",
        telegramDeliveryError=None,
        nextAttemptAt=None,
    )
    return "delivered"


async def deliver_user_reports(limit: int = 5) -> int:
    if not config.telegram_reports_enabled:
        return 0
    reports = await _claimable_reports(limit)
    delivered = 0
    for report in reports:
        try:
            outcome = await _deliver(report)
            if outcome == "delivered":
                delivered += 1
        except Exception as exc:  # noqa: BLE001
            log.exception("User report delivery crashed for %s: %s", report.get("reportKey"), exc)
            try:
                await _mark(report["_id"], telegramDeliveryStatus="user_failed", telegramDeliveryError=str(exc)[:500])
            except Exception:  # noqa: BLE001
                pass
    return delivered


async def user_report_delivery_loop() -> None:
    """Background loop for private user report delivery. Never crashes worker."""
    while True:
        try:
            await deliver_user_reports()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            log.exception("User report delivery loop failed: %s", exc)
        await asyncio.sleep(max(2.0, config.report_loop_sec))
