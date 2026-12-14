"""MongoDB/GridFS helpers for Telegram trading reports."""
from __future__ import annotations

import hashlib
import io
from datetime import datetime, timezone
from typing import Any, Optional

from motor.motor_asyncio import AsyncIOMotorGridFSBucket

from database import col, get_db
from logging_config import get_logger
from report_content import (
    DEFAULT_WEBSITE,
    GRIDFS_BUCKET,
    REPORTS_COLLECTION,
    SETTINGS_COLLECTION,
    balance_field,
    completion_report_key,
    is_authorized_user,
    launch_report_key,
)

log = get_logger("report_store")


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _as_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [str(v) for v in value if v]


def _gridfs() -> AsyncIOMotorGridFSBucket:
    return AsyncIOMotorGridFSBucket(get_db(), bucket_name=GRIDFS_BUCKET)


async def store_report_image(*, report_key: str, report_type: str, image_bytes: bytes, filename: str = "report.png") -> Any:
    bucket = _gridfs()
    metadata = {
        "reportKey": report_key,
        "reportType": report_type,
        "imageHash": hashlib.sha256(image_bytes).hexdigest(),
        "size": len(image_bytes),
    }
    return await bucket.upload_from_stream(filename, io.BytesIO(image_bytes), metadata=metadata)


async def load_report_image(file_id: Any) -> bytes:
    bucket = _gridfs()
    grid_out = await bucket.open_download_stream(file_id)
    try:
        return await grid_out.read()
    finally:
        close = grid_out.close()
        if close is not None:
            await close


async def delete_report_image(file_id: Any) -> None:
    if not file_id:
        return
    try:
        await _gridfs().delete(file_id)
    except Exception as exc:  # noqa: BLE001
        log.warning("Failed to delete report image %s: %s", file_id, exc)


async def _launch_payload(user_id: str, account_mode: str, bot_run_id: str) -> Optional[dict]:
    doc = await col(REPORTS_COLLECTION).find_one(
        {"reportKey": launch_report_key(user_id, account_mode, bot_run_id)},
        {"payload": 1},
    )
    payload = (doc or {}).get("payload")
    return payload if isinstance(payload, dict) else None


def _config_snapshot(cfg: dict) -> dict:
    risk = cfg.get("riskLimits") or {}
    martingale = cfg.get("martingale") or {}
    return {
        "stakeAmount": cfg.get("stakeAmount"),
        "takeProfit": risk.get("takeProfit"),
        "stopLoss": risk.get("stopLoss"),
        "maxOpenContracts": risk.get("maxOpenContracts"),
        "maxStake": risk.get("maxStake"),
        "durationSec": risk.get("durationSec"),
        "strategyLookbackTicks": risk.get("strategyLookbackTicks"),
        "martingale": {
            "enabled": bool(martingale.get("enabled")),
            "multiplier": martingale.get("multiplier"),
            "maxSteps": martingale.get("maxSteps"),
        },
        "selectedInstruments": _as_list(cfg.get("selectedInstruments")),
        "resolvedInstruments": _as_list(cfg.get("resolvedInstruments")),
        "strategyVersion": cfg.get("strategyVersion"),
        "currency": "USD",
    }


async def ensure_launch_report(user: dict, cfg: dict) -> Optional[str]:
    """Create the launch announcement report record for a new bot run.

    Safe to call repeatedly: reportKey is unique and $setOnInsert preserves the
    first lifecycle state. Returns the reportKey or None when not applicable.
    """
    if not is_authorized_user(user):
        return None
    user_id = str(user.get("_id") or "")
    account_mode = cfg.get("accountMode") or "demo"
    bot_run_id = cfg.get("botRunId")
    if not user_id or not bot_run_id:
        return None

    key = launch_report_key(user_id, account_mode, bot_run_id)
    config_snapshot = _config_snapshot(cfg)
    started_at = cfg.get("startedAt") or _now()
    starting_balance = user.get(balance_field(account_mode))

    payload = {
        "reportType": "launch",
        "accountMode": account_mode,
        "botRunId": bot_run_id,
        "website": DEFAULT_WEBSITE,
        "generatedAt": _now().isoformat(),
        "config": config_snapshot,
        "session": {
            "startedAt": started_at.isoformat() if hasattr(started_at, "isoformat") else started_at,
            "startingBalance": starting_balance,
        },
        "results": {},
    }

    doc = {
        "reportKey": key,
        "reportType": "launch",
        "userId": user_id,
        "userEmail": user.get("email"),
        "userName": user.get("name") or user.get("username") or None,
        "audience": "channel",
        "accountMode": account_mode,
        "botRunId": bot_run_id,
        "status": "pending_generation",
        "approvalStatus": "pending",
        "completionReason": None,
        "sessionStartedAt": started_at,
        "sessionCompletedAt": None,
        "startingBalance": starting_balance,
        "endingBalance": None,
        "stakeAmount": config_snapshot.get("stakeAmount"),
        "takeProfit": config_snapshot.get("takeProfit"),
        "stopLoss": config_snapshot.get("stopLoss"),
        "martingaleEnabled": bool((config_snapshot.get("martingale") or {}).get("enabled")),
        "strategyVersion": config_snapshot.get("strategyVersion"),
        "markets": config_snapshot.get("resolvedInstruments") or config_snapshot.get("selectedInstruments") or [],
        "payload": payload,
        "caption": None,
        "image": {"mimeType": "image/png", "fileId": None, "size": None, "hash": None, "generatedAt": None, "status": "pending"},
        "generationError": None,
        "imageGenerationStatus": "pending",
        "generationAttempts": 0,
        "telegramChatId": None,
        "telegramMessageId": None,
        "telegramSentAt": None,
        "telegramDeliveryStatus": "not_sent",
        "telegramDeliveryError": None,
        "telegramAttempts": 0,
        "lastTelegramAttemptAt": None,
        "nextAttemptAt": None,
        "publicationError": None,
        "approvalHistory": [],
        "createdAt": _now(),
        "updatedAt": _now(),
    }

    await col(REPORTS_COLLECTION).update_one({"reportKey": key}, {"$setOnInsert": doc}, upsert=True)
    return key


async def ensure_completion_report(user: dict, cfg: dict, reason: str = "manual") -> Optional[str]:
    """Create the completion report record for a stopped run.

    Every user gets a private completion report for their library; only the
    authorized admin's reports are eligible for Telegram channel publication.
    Safe to call repeatedly: reportKey is unique and $setOnInsert preserves
    the first lifecycle state.
    """
    user_id = str(user.get("_id") or "")
    account_mode = cfg.get("accountMode") or "demo"
    bot_run_id = cfg.get("botRunId")
    if not user_id or not bot_run_id:
        return None

    key = completion_report_key(user_id, account_mode, bot_run_id)
    launch = await _launch_payload(user_id, account_mode, bot_run_id)
    launch_session = (launch or {}).get("session") if isinstance((launch or {}).get("session"), dict) else {}
    launch_config = (launch or {}).get("config") if isinstance((launch or {}).get("config"), dict) else {}

    open_count = await col("bot_transactions").count_documents(
        {"userId": user_id, "accountType": account_mode, "botRunId": bot_run_id, "status": "open"}
    )
    status = "waiting_for_settlement" if open_count > 0 else "pending_generation"
    now = _now()
    stopped_at = cfg.get("stoppedAt") or cfg.get("pausedAt") or now
    started_at = cfg.get("startedAt") or launch_session.get("startedAt")

    config_snapshot = _config_snapshot(cfg)
    if launch_config:
        # Prefer the immutable launch-time market/config snapshot when present.
        for field in ("selectedInstruments", "resolvedInstruments", "strategyVersion", "stakeAmount", "takeProfit", "stopLoss", "durationSec"):
            if config_snapshot.get(field) in (None, [], {}) and launch_config.get(field) not in (None, [], {}):
                config_snapshot[field] = launch_config.get(field)
        if launch_config.get("martingale") and not any(config_snapshot["martingale"].values()):
            config_snapshot["martingale"] = launch_config.get("martingale")

    payload = {
        "reportType": "completion",
        "accountMode": account_mode,
        "botRunId": bot_run_id,
        "website": (launch or {}).get("website") or DEFAULT_WEBSITE,
        "generatedAt": now.isoformat(),
        "config": config_snapshot,
        "session": {
            "startedAt": started_at.isoformat() if hasattr(started_at, "isoformat") else started_at,
            "completedAt": stopped_at.isoformat() if hasattr(stopped_at, "isoformat") else stopped_at,
            "completionReason": reason,
            "startingBalance": launch_session.get("startingBalance"),
            "endingBalance": None,
        },
        "results": {},
    }

    field = balance_field(account_mode)
    doc = {
        "reportKey": key,
        "reportType": "completion",
        "userId": user_id,
        "userEmail": user.get("email"),
        "userName": user.get("name") or user.get("username") or None,
        "audience": "channel" if is_authorized_user(user) else "user",
        "accountMode": account_mode,
        "botRunId": bot_run_id,
        "status": status,
        "approvalStatus": "pending",
        "completionReason": reason,
        "sessionStartedAt": started_at,
        "sessionCompletedAt": stopped_at,
        "startingBalance": launch_session.get("startingBalance"),
        "endingBalance": None,
        "stakeAmount": config_snapshot.get("stakeAmount"),
        "takeProfit": config_snapshot.get("takeProfit"),
        "stopLoss": config_snapshot.get("stopLoss"),
        "martingaleEnabled": bool((config_snapshot.get("martingale") or {}).get("enabled")),
        "strategyVersion": config_snapshot.get("strategyVersion"),
        "markets": config_snapshot.get("resolvedInstruments") or config_snapshot.get("selectedInstruments") or [],
        "payload": payload,
        "caption": None,
        "image": {"mimeType": "image/png", "fileId": None, "size": None, "hash": None, "generatedAt": None, "status": "pending"},
        "generationError": None,
        "imageGenerationStatus": "pending",
        "generationAttempts": 0,
        "telegramChatId": None,
        "telegramMessageId": None,
        "telegramSentAt": None,
        "telegramDeliveryStatus": "not_sent",
        "telegramDeliveryError": None,
        "telegramAttempts": 0,
        "lastTelegramAttemptAt": None,
        "nextAttemptAt": None,
        "publicationError": None,
        "approvalHistory": [],
        "createdAt": now,
        "updatedAt": now,
    }
    # Keep a reference to the account balance field for audit only; do not store secrets.
    doc["balanceField"] = field

    await col(REPORTS_COLLECTION).update_one({"reportKey": key}, {"$setOnInsert": doc}, upsert=True)
    return key
