"""Telegram trading report worker.

Generates branded PNG reports, stores them in GridFS, and publishes approved
reports to Telegram only when explicitly enabled. All work is driven by
MongoDB documents so it survives worker restarts.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Optional

from bson import ObjectId
from pymongo import ReturnDocument

from config import config
from database import col
from logging_config import get_logger
from report_content import (
    GRIDFS_BUCKET,
    REPORTS_COLLECTION,
    SETTINGS_COLLECTION,
    balance_field,
    build_completion_caption,
    build_launch_caption,
    completion_report_key,
    is_authorized_user,
    launch_report_key,
    session_duration_seconds,
)
from report_store import (
    delete_report_image,
    ensure_completion_report,
    ensure_launch_report,
    load_report_image,
    store_report_image,
)
from telegram_sender import (
    TelegramAPIError,
    TelegramRateLimitError,
    TelegramUncertainError,
    send_photo,
)

log = get_logger("report_engine")

GENERATION_STATUSES = ("pending_generation", "waiting_for_settlement")
PUBLICATION_STATUS = "publish_pending"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _reports():
    return col(REPORTS_COLLECTION)


def _truncate(value: Any, limit: int = 1200) -> Optional[str]:
    if value is None:
        return None
    text = str(value)
    return text[:limit]


async def _update_settings() -> None:
    now = _now()
    await col(SETTINGS_COLLECTION).update_one(
        {"key": "telegram_reports"},
        {
            "$set": {
                "reportsEnabled": bool(config.telegram_reports_enabled),
                "publishEnabled": bool(config.telegram_reports_publish_enabled),
                "workerId": config.telegram_bot_token and "configured" or "missing_token",
                "updatedAt": now,
            },
            "$setOnInsert": {"key": "telegram_reports", "createdAt": now},
        },
        upsert=True,
    )


async def _load_user(user_id: Any) -> Optional[dict]:
    try:
        oid = user_id if isinstance(user_id, ObjectId) else ObjectId(str(user_id))
    except Exception:
        return None
    return await col("users").find_one({"_id": oid})


def _open_contract_filter(report: dict) -> dict:
    return {
        "userId": report.get("userId"),
        "accountType": report.get("accountMode") or "demo",
        "botRunId": report.get("botRunId"),
        "status": "open",
    }


async def _claim_generation(report_id: Any) -> Optional[dict]:
    now = _now()
    lease_until = now + timedelta(seconds=max(30, config.report_processing_lease_sec))
    return await _reports().find_one_and_update(
        {
            "_id": report_id,
            "$or": [
                {"status": {"$in": list(GENERATION_STATUSES)}},
                {"status": "generating", "processingLeaseExpiresAt": {"$lt": now}},
            ],
        },
        {
            "$set": {
                "status": "generating",
                "processingOwner": "report_worker",
                "processingLeaseExpiresAt": lease_until,
                "updatedAt": now,
            },
            "$inc": {"generationAttempts": 1},
        },
        return_document=ReturnDocument.AFTER,
    )


async def _claim_publication(report_id: Any) -> Optional[dict]:
    now = _now()
    lease_until = now + timedelta(seconds=max(30, config.report_processing_lease_sec))
    return await _reports().find_one_and_update(
        {
            "_id": report_id,
            "$or": [
                {"status": PUBLICATION_STATUS, "$or": [{"nextAttemptAt": {"$exists": False}}, {"nextAttemptAt": None}, {"nextAttemptAt": {"$lte": now}}]},
                {"status": "publishing", "processingLeaseExpiresAt": {"$lt": now}},
            ],
        },
        {
            "$set": {
                "status": "publishing",
                "processingOwner": "report_worker",
                "processingLeaseExpiresAt": lease_until,
                "updatedAt": now,
            },
            "$inc": {"telegramAttempts": 1},
        },
        return_document=ReturnDocument.AFTER,
    )


async def _clear_processing(report_id: Any, **fields) -> None:
    update = {
        "$set": {
            "processingOwner": None,
            "processingLeaseExpiresAt": None,
            "updatedAt": _now(),
            **fields,
        }
    }
    await _reports().update_one({"_id": report_id}, update)


async def _fail_generation(report: dict, exc: Exception) -> None:
    await _clear_processing(
        report["_id"],
        status="failed",
        imageGenerationStatus="failed",
        generationError=_truncate(exc),
    )


async def _completion_metrics(report: dict, user: dict) -> dict[str, Any]:
    user_id = report.get("userId")
    account_mode = report.get("accountMode") or "demo"
    bot_run_id = report.get("botRunId")
    settled = await col("bot_transactions").find(
        {
            "userId": user_id,
            "accountType": account_mode,
            "botRunId": bot_run_id,
            "status": "settled",
        },
        {
            "profitLoss": 1,
            "outcome": 1,
            "instrument": 1,
            "settledAt": 1,
            "stake": 1,
            "stakeDecimal": 1,
        },
    ).to_list(length=None)

    total = len(settled)
    wins = sum(1 for tx in settled if tx.get("outcome") == "won")
    losses = sum(1 for tx in settled if tx.get("outcome") == "lost")
    gross_profit = Decimal("0")
    gross_loss = Decimal("0")
    net = Decimal("0")
    total_staked = Decimal("0")
    latest_settled = None
    instruments = set()
    for tx in settled:
        pnl = Decimal(str(tx.get("profitLoss") or 0))
        net += pnl
        stake = tx.get("stake") or tx.get("stakeDecimal")
        if stake is not None:
            total_staked += Decimal(str(stake))
        if pnl > 0:
            gross_profit += pnl
        elif pnl < 0:
            gross_loss += -pnl
        if tx.get("instrument"):
            instruments.add(str(tx["instrument"]))
        settled_at = tx.get("settledAt")
        if isinstance(settled_at, datetime) and (latest_settled is None or settled_at > latest_settled):
            latest_settled = settled_at

    pending = await col("bot_transactions").count_documents(_open_contract_filter(report))
    payload = report.get("payload") if isinstance(report.get("payload"), dict) else {}
    session = payload.get("session") if isinstance(payload.get("session"), dict) else {}
    config_snapshot = payload.get("config") if isinstance(payload.get("config"), dict) else {}

    # Prefer immutable launch-time starting data when available.
    launch_payload = None
    try:
        launch_doc = await col(REPORTS_COLLECTION).find_one(
            {"reportKey": launch_report_key(str(user_id), account_mode, str(bot_run_id))},
            {"payload": 1},
        )
        launch_payload = (launch_doc or {}).get("payload")
    except Exception:
        launch_payload = None
    launch_session = launch_payload.get("session") if isinstance((launch_payload or {}).get("session"), dict) else {}
    launch_config = launch_payload.get("config") if isinstance((launch_payload or {}).get("config"), dict) else {}

    ending_balance = user.get(balance_field(account_mode))
    starting_balance = session.get("startingBalance")
    if starting_balance is None:
        starting_balance = launch_session.get("startingBalance")
    if starting_balance is None and ending_balance is not None:
        # Non-admin users do not get a launch report, so derive the run's
        # starting balance from the ending balance and settled/open P/L.
        open_staked = Decimal("0")
        open_txs = await col("bot_transactions").find(
            _open_contract_filter(report), {"stake": 1, "stakeDecimal": 1}
        ).to_list(length=None)
        for tx in open_txs:
            stake = tx.get("stake") or tx.get("stakeDecimal")
            if stake is not None:
                open_staked += Decimal(str(stake))
        starting_balance = float(Decimal(str(ending_balance)) - net + open_staked)
    completed_at = latest_settled or session.get("completedAt") or report.get("sessionCompletedAt") or _now()
    started_at = session.get("startedAt") or report.get("sessionStartedAt") or launch_session.get("startedAt")
    duration_seconds = session.get("durationSeconds")
    if duration_seconds is None:
        duration_seconds = session_duration_seconds(started_at, completed_at)

    resolved = sorted(set(instruments) | set(config_snapshot.get("resolvedInstruments") or []) | set(config_snapshot.get("selectedInstruments") or []))
    if not config_snapshot and launch_config:
        config_snapshot = launch_config
    if launch_config.get("resolvedInstruments") or launch_config.get("selectedInstruments"):
        resolved = sorted(set(resolved) | set(launch_config.get("resolvedInstruments") or []) | set(launch_config.get("selectedInstruments") or []))

    results = {
        "totalTrades": total,
        "winningTrades": wins,
        "losingTrades": losses,
        "pendingTrades": pending,
        "winRate": (wins / total * 100) if total else 0,
        "grossProfit": float(gross_profit),
        "grossLoss": float(gross_loss),
        "netProfitLoss": float(net),
        "totalStaked": float(total_staked),
    }
    session_update = {
        "startedAt": started_at,
        "completedAt": completed_at,
        "completionReason": session.get("completionReason") or report.get("completionReason") or "manual",
        "durationSeconds": duration_seconds,
        "startingBalance": starting_balance,
        "endingBalance": ending_balance,
    }
    return {
        "results": results,
        "session": session_update,
        "resolvedInstruments": resolved,
        "config_snapshot": config_snapshot,
    }


async def _prepare_payload(report: dict, user: dict) -> tuple[dict, dict]:
    payload = report.get("payload") if isinstance(report.get("payload"), dict) else {}
    payload = dict(payload)
    payload.setdefault("reportType", report.get("reportType"))
    payload.setdefault("accountMode", report.get("accountMode"))
    payload.setdefault("botRunId", report.get("botRunId"))
    payload.setdefault("website", "https://securerise.com")
    payload["generatedAt"] = _now().isoformat()
    payload["user"] = {
        "name": user.get("name") or user.get("username") or None,
        "email": user.get("email"),
    }

    top_level: dict[str, Any] = {}
    if report.get("demo"):
        # Demo/preview reports carry their own payload — never aggregate
        # real bot_transactions for them.
        if report.get("reportType") == "completion":
            results = payload.get("results") if isinstance(payload.get("results"), dict) else {}
            session = payload.get("session") if isinstance(payload.get("session"), dict) else {}
            top_level = {
                "totalTrades": results.get("totalTrades"),
                "winningTrades": results.get("winningTrades"),
                "losingTrades": results.get("losingTrades"),
                "pendingTrades": results.get("pendingTrades"),
                "winRate": results.get("winRate"),
                "grossProfit": results.get("grossProfit"),
                "grossLoss": results.get("grossLoss"),
                "netProfitLoss": results.get("netProfitLoss"),
                "endingBalance": session.get("endingBalance"),
                "sessionCompletedAt": session.get("completedAt"),
            }
        return payload, top_level
    if report.get("reportType") == "completion":
        metrics = await _completion_metrics(report, user)
        payload["results"] = metrics["results"]
        payload["session"] = {**(payload.get("session") if isinstance(payload.get("session"), dict) else {}), **metrics["session"]}
        cfg = payload.get("config") if isinstance(payload.get("config"), dict) else {}
        cfg = dict(cfg)
        cfg["resolvedInstruments"] = metrics["resolvedInstruments"]
        if metrics.get("config_snapshot"):
            for key, value in metrics["config_snapshot"].items():
                if cfg.get(key) in (None, [], {}) and value not in (None, [], {}):
                    cfg[key] = value
        payload["config"] = cfg
        top_level = {
            "totalTrades": metrics["results"]["totalTrades"],
            "winningTrades": metrics["results"]["winningTrades"],
            "losingTrades": metrics["results"]["losingTrades"],
            "pendingTrades": metrics["results"]["pendingTrades"],
            "winRate": metrics["results"]["winRate"],
            "grossProfit": metrics["results"]["grossProfit"],
            "grossLoss": metrics["results"]["grossLoss"],
            "netProfitLoss": metrics["results"]["netProfitLoss"],
            "endingBalance": metrics["session"].get("endingBalance"),
            "sessionCompletedAt": metrics["session"].get("completedAt"),
            "markets": metrics["resolvedInstruments"],
        }
    return payload, top_level


async def _generate_and_store(report: dict, user: dict) -> None:
    # Imported lazily so the worker still starts if Pillow is not installed yet.
    from report_renderer import generate_completion_image, generate_launch_image

    payload, top_level = await _prepare_payload(report, user)
    if report.get("reportType") == "completion":
        caption = build_completion_caption(payload)
        image_bytes = generate_completion_image(payload)
    else:
        caption = build_launch_caption(payload)
        image_bytes = generate_launch_image(payload)

    image_hash = __import__("hashlib").sha256(image_bytes).hexdigest()
    file_id = await store_report_image(
        report_key=str(report.get("reportKey") or report["_id"]),
        report_type=str(report.get("reportType") or "report"),
        image_bytes=image_bytes,
        filename=f"secure-rise-{report.get('reportType')}-{report.get('botRunId')}.png",
    )
    old_file_id = ((report.get("image") or {}).get("fileId"))
    if old_file_id and old_file_id != file_id:
        await delete_report_image(old_file_id)

    now = _now()
    is_admin = is_authorized_user(user)
    # Auto-approve on generation. Already-delivered reports keep their status so
    # a regeneration can never trigger a duplicate Telegram send. Only the
    # authorized admin's reports are eligible for channel publication — every
    # other user's report is private and lands in their dashboard library.
    already_sent = bool(report.get("telegramMessageId")) or report.get("telegramDeliveryStatus") == "published"
    if already_sent:
        final_status = "published"
    elif not is_admin:
        final_status = "user_ready"
    elif config.telegram_reports_publish_enabled:
        final_status = PUBLICATION_STATUS
    else:
        final_status = "ready_for_review"
    update = {
        "$set": {
            "status": final_status,
            "approvalStatus": "approved",
            "audience": "channel" if is_admin else "user",
            "payload": payload,
            "caption": caption,
            "image": {
                "mimeType": "image/png",
                "fileId": file_id,
                "size": len(image_bytes),
                "hash": image_hash,
                "generatedAt": now,
                "status": "stored",
            },
            "imageGenerationStatus": "stored",
            "generationError": None,
            "processingOwner": None,
            "processingLeaseExpiresAt": None,
            "updatedAt": now,
            **top_level,
        },
        "$push": {
            "approvalHistory": {
                "action": "approved",
                "by": "auto",
                "at": now,
                "note": "Auto-approved on image generation",
            }
        },
    }
    await _reports().update_one({"_id": report["_id"]}, update)


async def process_generation_reports(limit: int = 10) -> int:
    if not config.telegram_reports_enabled:
        return 0
    now = _now()
    candidates = await _reports().find(
        {
            "$or": [
                {"status": {"$in": list(GENERATION_STATUSES)}},
                {"status": "generating", "processingLeaseExpiresAt": {"$lt": now}},
            ]
        },
        {"payload": 0},
    ).sort("createdAt", 1).limit(limit).to_list(length=limit)

    processed = 0
    for candidate in candidates:
        if candidate.get("status") == "waiting_for_settlement":
            open_count = await col("bot_transactions").count_documents(_open_contract_filter(candidate))
            if open_count > 0:
                continue
        claimed = await _claim_generation(candidate["_id"])
        if not claimed:
            continue
        try:
            user = await _load_user(claimed.get("userId"))
            if not user:
                raise PermissionError("Report user no longer exists")
            if claimed.get("reportType") == "launch" and not is_authorized_user(user):
                raise PermissionError("Launch reports are restricted to the authorized Secure Rise admin")
            await _generate_and_store(claimed, user)
            processed += 1
        except Exception as exc:  # noqa: BLE001
            log.exception("Report generation failed for %s: %s", claimed.get("reportKey"), exc)
            await _fail_generation(claimed, exc)
    return processed


async def _disable_pending_publications() -> int:
    now = _now()
    result = await _reports().update_many(
        {"status": PUBLICATION_STATUS},
        {
            "$set": {
                "status": "approved",
                "telegramDeliveryStatus": "disabled",
                "publicationError": "Publication disabled by TELEGRAM_REPORTS_PUBLISH_ENABLED=false",
                "processingOwner": None,
                "processingLeaseExpiresAt": None,
                "updatedAt": now,
            }
        },
    )
    return result.modified_count


async def _publish_report(report: dict) -> None:
    report_id = report["_id"]
    try:
        if not config.telegram_reports_publish_enabled:
            await _clear_processing(
                report_id,
                status="approved",
                telegramDeliveryStatus="disabled",
                publicationError="Publication disabled by TELEGRAM_REPORTS_PUBLISH_ENABLED=false",
            )
            return
        if report.get("approvalStatus") != "approved" or report.get("status") != "publishing":
            raise TelegramAPIError("Report is not approved for publication")
        image = report.get("image") or {}
        file_id = image.get("fileId")
        caption = report.get("caption")
        if not file_id or not caption:
            raise TelegramAPIError("Report image or caption is missing")

        image_bytes = await load_report_image(file_id)
        chat_id = report.get("telegramChatId") or config.telegram_channel_id
        result = await asyncio.to_thread(send_photo, chat_id, image_bytes, caption)
        message_id = result.get("message_id")
        chat = result.get("chat") if isinstance(result.get("chat"), dict) else {}
        now = _now()
        await _clear_processing(
            report_id,
            status="published",
            telegramChatId=str(chat.get("id") or chat_id),
            telegramMessageId=message_id,
            telegramSentAt=now,
            telegramDeliveryStatus="published",
            telegramDeliveryError=None,
            publicationError=None,
            nextAttemptAt=None,
        )
    except TelegramRateLimitError as exc:
        retry_after = exc.retry_after if exc.retry_after and exc.retry_after > 0 else 60.0
        await _clear_processing(
            report_id,
            status=PUBLICATION_STATUS,
            telegramDeliveryStatus="retry_scheduled",
            telegramDeliveryError=_truncate(exc),
            publicationError=_truncate(exc),
            nextAttemptAt=_now() + timedelta(seconds=retry_after),
        )
    except TelegramUncertainError as exc:
        await _clear_processing(
            report_id,
            status="failed",
            telegramDeliveryStatus="uncertain",
            telegramDeliveryError=_truncate(exc),
            publicationError=_truncate(exc),
            nextAttemptAt=None,
        )
    except TelegramAPIError as exc:
        await _clear_processing(
            report_id,
            status="failed",
            telegramDeliveryStatus="failed",
            telegramDeliveryError=_truncate(exc),
            publicationError=_truncate(exc),
            nextAttemptAt=None,
        )
    except Exception as exc:  # noqa: BLE001
        log.exception("Unexpected Telegram publish failure for %s", report.get("reportKey"))
        await _clear_processing(
            report_id,
            status="failed",
            telegramDeliveryStatus="failed",
            telegramDeliveryError=_truncate(exc),
            publicationError=_truncate(exc),
            nextAttemptAt=None,
        )


async def process_publication_reports(limit: int = 5) -> int:
    if not config.telegram_reports_enabled:
        return 0
    now = _now()
    if not config.telegram_reports_publish_enabled:
        await _disable_pending_publications()
        return 0

    candidates = await _reports().find(
        {
            "$or": [
                {
                    "status": PUBLICATION_STATUS,
                    "$or": [
                        {"nextAttemptAt": {"$exists": False}},
                        {"nextAttemptAt": None},
                        {"nextAttemptAt": {"$lte": now}},
                    ],
                },
                {"status": "publishing", "processingLeaseExpiresAt": {"$lt": now}},
            ]
        }
    ).sort("updatedAt", 1).limit(limit).to_list(length=limit)

    processed = 0
    for candidate in candidates:
        claimed = await _claim_publication(candidate["_id"])
        if not claimed:
            continue
        await _publish_report(claimed)
        processed += 1
    return processed


async def _completion_reason_for_run(user_id: str, bot_run_id: str) -> str:
    """Best-effort completion reason from the activity journal."""
    try:
        entries = await col("bot_activity_logs").find(
            {"userId": user_id, "botRunId": bot_run_id, "kind": {"$in": ["staking_rule", "bot_stopped"]}},
            {"kind": 1, "message": 1},
        ).sort("createdAt", -1).limit(1).to_list(length=1)
    except Exception:
        return "manual"
    if not entries:
        return "manual"
    entry = entries[0]
    if entry.get("kind") == "staking_rule":
        msg = str(entry.get("message") or "").lower()
        if "take profit" in msg:
            return "take_profit"
        if "stop loss" in msg:
            return "stop_loss"
        return "staking_rule"
    return "manual"


async def ensure_reports_for_bot_configs() -> int:
    """Backstop: make sure report jobs exist for every user's bot_configs,
    even if the Next.js hook or the engine hook missed an event (worker
    restart, transient DB error). Launch reports are admin-only; completion
    reports are created for every user. Idempotent — reportKey uniqueness
    prevents duplicates."""
    created = 0
    try:
        configs = await col("bot_configs").find(
            {"accountMode": {"$in": ["demo", "live"]}, "botRunId": {"$exists": True, "$ne": None}}
        ).to_list(length=500)
    except Exception as exc:  # noqa: BLE001
        log.warning("Report backstop config scan failed: %s", exc)
        return 0
    if not configs:
        return 0

    user_ids = {str(c.get("userId")) for c in configs if c.get("userId")}
    users_by_id: dict[str, dict] = {}
    for uid in user_ids:
        try:
            user = await col("users").find_one({"_id": ObjectId(uid)})
        except Exception:
            user = None
        if user:
            users_by_id[uid] = user

    for cfg in configs:
        uid = str(cfg.get("userId") or "")
        user = users_by_id.get(uid)
        if not user or not cfg.get("botRunId"):
            continue
        admin = is_authorized_user(user)
        account_mode = cfg.get("accountMode") or "demo"
        try:
            if cfg.get("status") in ("active", "paused", "starting", "error"):
                if not admin:
                    continue  # launch announcements are admin-only
                key = launch_report_key(uid, account_mode, str(cfg.get("botRunId")))
                exists = await _reports().find_one({"reportKey": key}, {"_id": 1})
                if not exists:
                    await ensure_launch_report(user, cfg)
                    created += 1
            elif cfg.get("status") == "stopped":
                key = completion_report_key(uid, account_mode, str(cfg.get("botRunId")))
                exists = await _reports().find_one({"reportKey": key}, {"_id": 1})
                if not exists:
                    reason = await _completion_reason_for_run(uid, str(cfg.get("botRunId")))
                    await ensure_completion_report(user, cfg, reason)
                    created += 1
        except Exception as exc:  # noqa: BLE001
            log.warning("Report backstop failed for config %s: %s", cfg.get("_id"), exc)
    return created


async def report_worker_loop() -> None:
    """Long-running report processor. Never allowed to crash the worker."""
    while True:
        try:
            await _update_settings()
            if config.telegram_reports_enabled:
                await ensure_reports_for_bot_configs()
                await process_generation_reports()
                await process_publication_reports()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            log.exception("Report worker cycle failed: %s", exc)
        await asyncio.sleep(max(2.0, config.report_loop_sec))
