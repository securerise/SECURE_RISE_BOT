"""Auto bot session engine.

Per-user scheduled LIVE trading sessions configured from the web dashboard
(`auto_bot_configs` collection). Each user may define morning / afternoon /
night windows; inside a window the engine keeps the user's single live
`bot_configs` doc active with parameters taken from a rotating list of
"stake logics". A completed trade = a settled contract. When the session's
settled-trade quota is reached, or the window closes, the run is stopped and
the normal Telegram launch/completion report pipeline fires unchanged.

Hard rules (mirroring bot_engine):
- Only accountMode "live" is managed here, and only while the user's
  users.liveBot subscription is unexpired.
- The engine never touches a live config that is 'paused' (explicit user
  pause wins) or that is active under a different botRunId (a manual run in
  progress wins over the auto schedule).
"""
from __future__ import annotations

import asyncio
import uuid
from datetime import datetime, time as dtime, timedelta, timezone
from decimal import Decimal
from typing import Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from bson import ObjectId

from config import config
from database import col
from logging_config import get_logger
from status import set_status

log = get_logger("auto_bot")

AUTO_CONFIGS = "auto_bot_configs"
BOT_CONFIGS = "bot_configs"
TRANSACTIONS = "bot_transactions"
USERS = "users"
ACTIVITY = "bot_activity_logs"
REPORTS = "telegram_reports"

SESSION_KEYS = ("morning", "afternoon", "night")
DEFAULT_TIMEZONE = "UTC"
MAX_CONFIGS_PER_CYCLE = 200


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _as_utc(dt) -> Optional[datetime]:
    if dt is None:
        return None
    if isinstance(dt, datetime):
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    return None


def _parse_hhmm(value) -> Optional[dtime]:
    if not isinstance(value, str):
        return None
    try:
        hh, mm = value.strip().split(":")
        return dtime(int(hh), int(mm))
    except Exception:
        return None


def _tz(name: Optional[str]) -> timezone:
    try:
        return ZoneInfo((name or DEFAULT_TIMEZONE).strip() or DEFAULT_TIMEZONE)
    except (ZoneInfoNotFoundError, ValueError):
        return timezone.utc


def _window_contains(start: dtime, end: dtime, t: dtime) -> bool:
    """True when local time t is inside [start, end). Supports overnight wrap."""
    if start == end:
        return False
    if start < end:
        return start <= t < end
    return t >= start or t < end


def _session_date_for(name: str, sess: dict, now_local: datetime) -> str:
    """Local date the current session window started on (handles wrap)."""
    start = _parse_hhmm(sess.get("start"))
    end = _parse_hhmm(sess.get("end"))
    if start and end and start > end and now_local.time() < end:
        return (now_local - timedelta(days=1)).date().isoformat()
    return now_local.date().isoformat()


def _active_session(sessions: dict, now_local: datetime) -> tuple[Optional[str], Optional[str]]:
    """Return (session_name, session_key) for the window containing now."""
    for name in SESSION_KEYS:
        sess = sessions.get(name) or {}
        if not sess.get("enabled"):
            continue
        start = _parse_hhmm(sess.get("start"))
        end = _parse_hhmm(sess.get("end"))
        if not start or not end:
            continue
        if _window_contains(start, end, now_local.time()):
            mode = "demo" if sess.get("accountMode") == "demo" else "live"
            key = f"{name}:{_session_date_for(name, sess, now_local)}:{mode}"
            return name, key
    return None, None


def _logics(sess: dict) -> list[dict]:
    raw = sess.get("stakeLogics")
    return [l for l in (raw or []) if isinstance(l, dict)] if isinstance(raw, list) else []


def _logic_params(sess: dict, logic: dict, fallback_symbols: list[str]) -> dict:
    """Map a stake logic onto bot_configs fields.

    Instruments are not user-configurable — auto sessions always trade the
    worker's TRADING_SYMBOLS (single pair).
    """
    risk: dict = {}
    tp = logic.get("takeProfit")
    sl = logic.get("stopLoss")
    if tp is not None:
        risk["takeProfit"] = tp
    if sl is not None:
        risk["stopLoss"] = sl
    moc = logic.get("maxOpenContracts")
    risk["maxOpenContracts"] = int(moc) if moc else 1
    dur = logic.get("durationSec")
    if dur:
        risk["durationSec"] = int(dur)
    mg = logic.get("martingale") or {}
    martingale = {
        "enabled": bool(mg.get("enabled")),
        "multiplier": mg.get("multiplier") or 2,
        "maxSteps": int(mg.get("maxSteps") or 3),
    }
    return {
        "stakeAmount": logic.get("stakeAmount") or config.default_stake,
        "riskLimits": risk,
        "selectedInstruments": list(fallback_symbols),
        "strategyVersion": config.strategy_version,
        "martingale": martingale,
    }


async def _settled_count(user_id: str, bot_run_id: str, account_type: str) -> int:
    return await col(TRANSACTIONS).count_documents(
        {"userId": user_id, "accountType": account_type, "botRunId": bot_run_id, "status": "settled"}
    )


async def _session_pnl(user_oid, bot_run_id: str, account_type: str) -> Decimal:
    rows = await col(TRANSACTIONS).find(
        {
            "userOid": user_oid,
            "accountType": account_type,
            "botRunId": bot_run_id,
            "status": "settled",
        },
        {"profitLoss": 1},
    ).to_list(length=None)
    total = Decimal("0")
    for r in rows:
        total += Decimal(str(r.get("profitLoss") or 0))
    return total


async def _log_activity(user_id: str, bot_run_id: Optional[str], kind: str, message: str, meta: Optional[dict] = None) -> None:
    try:
        await col(ACTIVITY).insert_one(
            {
                "userId": user_id,
                "botRunId": bot_run_id,
                "kind": kind,
                "message": message,
                "meta": meta or {},
                "createdAt": _now_utc(),
            }
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("auto-bot activity log failed: %s", exc)


async def _completion_report_exists(user_id: str, account_type: str, bot_run_id: str) -> bool:
    from report_content import completion_report_key

    doc = await col(REPORTS).find_one({"reportKey": completion_report_key(user_id, account_type, bot_run_id)}, {"_id": 1})
    return doc is not None


async def _stop_bot_run(bot_cfg: dict, reason: str) -> None:
    now = _now_utc()
    await col(BOT_CONFIGS).update_one(
        {"_id": bot_cfg["_id"]},
        {"$set": {"status": "stopped", "stoppedAt": now, "updatedAt": now}},
    )
    stopped = dict(bot_cfg)
    stopped["status"] = "stopped"
    stopped["stoppedAt"] = now
    try:
        from report_store import ensure_completion_report

        user = await col(USERS).find_one({"_id": ObjectId(stopped["userId"])})
        if user:
            await ensure_completion_report(user, stopped, reason)
    except Exception as exc:  # noqa: BLE001
        log.warning("auto-bot completion report failed: %s", exc)


async def _clear_state(acfg: dict, *, reason: str, trades: int = 0, runs: int = 0) -> None:
    """Mark the session finished WITHOUT clearing sessionKey/tradesCompleted.

    Keeping the key is what stops the engine from immediately starting a
    fresh run for the same window after a trade_target / tp / sl finish —
    the quota is per session window per day, not per run.
    """
    await col(AUTO_CONFIGS).update_one(
        {"_id": acfg["_id"]},
        {
            "$set": {
                "state.activeSession": None,
                "state.botRunId": None,
                "state.tradesCompleted": trades,
                "state.runsCompleted": runs,
                "state.logicIndex": 0,
                "state.lastEndedAt": _now_utc(),
                "state.lastEndReason": reason,
                "state.preAutoConfig": None,
                # Cooldown: wait before the next session may start.
                "state.cooldownUntil": _now_utc() + timedelta(seconds=config.auto_bot_cooldown_sec),
                "updatedAt": _now_utc(),
            }
        },
    )


async def _finalize_session(acfg: dict, user: dict, reason: str, send_report: bool = True) -> None:
    """End the current auto session: stop our run (if still ours) and report."""
    state = acfg.get("state") or {}
    bot_run_id = state.get("botRunId")
    account_type = state.get("accountMode") or "live"
    user_id = str(user["_id"])
    trades = 0
    bot_cfg = None
    if bot_run_id:
        trades = await _settled_count(user_id, bot_run_id, account_type)
        bot_cfg = await col(BOT_CONFIGS).find_one({"userId": user_id, "accountMode": account_type})
        # Only stop the run if it is still the auto-managed one.
        if bot_cfg and bot_cfg.get("botRunId") == bot_run_id and bot_cfg.get("status") in ("active", "paused", "error"):
            await _stop_bot_run(bot_cfg, reason)
        if send_report and (trades > 0 or reason in ("take_profit", "stop_loss")):
            if not await _completion_report_exists(user_id, account_type, bot_run_id):
                stopped_cfg = dict(bot_cfg) if bot_cfg else {"userId": user_id, "accountMode": account_type, "botRunId": bot_run_id}
                stopped_cfg.setdefault("stoppedAt", _now_utc())
                try:
                    from report_store import ensure_completion_report

                    await ensure_completion_report(user, stopped_cfg, reason)
                except Exception as exc:  # noqa: BLE001
                    log.warning("auto-bot finalize report failed: %s", exc)
        # Restore the user's manual trading params now that the auto run is
        # over — auto sessions borrow the shared bot_configs doc.
        pre = state.get("preAutoConfig")
        if bot_cfg and bot_cfg.get("autoManaged") and bot_cfg.get("botRunId") == bot_run_id:
            try:
                restore: dict = {
                    "autoManaged": False,
                    "autoSession": None,
                    "martingaleLossStreak": 0,
                    "updatedAt": _now_utc(),
                }
                if pre:
                    restore.update(
                        {
                            "stakeAmount": pre.get("stakeAmount"),
                            "riskLimits": pre.get("riskLimits") or {},
                            "selectedInstruments": pre.get("selectedInstruments") or [],
                            "strategyVersion": pre.get("strategyVersion"),
                            "martingale": pre.get("martingale") or {"enabled": False},
                        }
                    )
                await col(BOT_CONFIGS).update_one({"_id": bot_cfg["_id"]}, {"$set": restore})
            except Exception as exc:  # noqa: BLE001
                log.warning("auto-bot manual-config restore failed: %s", exc)
    runs_done = int(state.get("runsCompleted") or 0) + 1
    await _clear_state(acfg, reason=reason, trades=trades, runs=runs_done)
    await _log_activity(
        user_id=user_id, bot_run_id=bot_run_id, kind="auto_session_ended",
        message=f"Auto session ended ({reason}), settled trades: {trades}",
        meta={"reason": reason, "trades": trades},
    )


async def _start_session(acfg: dict, user: dict, sess_name: str, sess_key: str, sess: dict, account_type: str, reset_runs: bool = True) -> None:
    user_id = str(user["_id"])
    logics = _logics(sess)
    if not logics:
        await _log_activity(user_id, None, "auto_session_skipped", f"{sess_name}: no stake logics configured")
        return
    logic = logics[0]
    params = _logic_params(sess, logic, list(config.trading_symbols))
    bot_run_id = f"auto-{account_type}-{user_id[-8:]}-{sess_key.replace(':', '-')}-{uuid.uuid4().hex[:6]}"
    now = _now_utc()

    bot_cfg = await col(BOT_CONFIGS).find_one({"userId": user_id, "accountMode": account_type})
    # A manual run currently active under a different run id wins — don't hijack.
    if bot_cfg and bot_cfg.get("status") == "active" and bot_cfg.get("botRunId") not in (None, bot_run_id):
        await _log_activity(
            user_id, None, "auto_session_deferred",
            f"{sess_name}: manual {account_type} run in progress, auto session deferred",
        )
        return

    # Snapshot the user's manual trading params so they can be restored when
    # the auto session ends — auto and manual share the same bot_configs doc.
    # Always snapshot when a doc exists: after a finalize the doc holds the
    # restored manual params even though autoManaged may still be flagged.
    pre_auto = None
    if bot_cfg:
        pre_auto = {
            "stakeAmount": bot_cfg.get("stakeAmount"),
            "riskLimits": bot_cfg.get("riskLimits") or {},
            "selectedInstruments": bot_cfg.get("selectedInstruments") or [],
            "strategyVersion": bot_cfg.get("strategyVersion"),
            "martingale": bot_cfg.get("martingale") or {"enabled": False},
        }

    await col(BOT_CONFIGS).update_one(
        {"userId": user_id, "accountMode": account_type},
        {
            "$set": {
                **params,
                "status": "active",
                "botRunId": bot_run_id,
                "autoManaged": True,
                "autoSession": sess_key,
                "startedAt": now,
                "stoppedAt": None,
                "pausedAt": None,
                "lastHeartbeat": now,
                "martingaleLossStreak": 0,
                "updatedAt": now,
            },
            "$setOnInsert": {"userId": user_id, "accountMode": account_type, "createdAt": now},
        },
        upsert=True,
    )
    cfg_doc = await col(BOT_CONFIGS).find_one({"userId": user_id, "accountMode": account_type})

    state_set = {
        "state.activeSession": sess_name,
        "state.sessionKey": sess_key,
        "state.accountMode": account_type,
        "state.botRunId": bot_run_id,
        "state.tradesCompleted": 0,
        "state.logicIndex": 0,
        "state.preAutoConfig": pre_auto,
        "state.cooldownUntil": None,
        "state.startedAt": now,
        "updatedAt": now,
    }
    if reset_runs:
        state_set["state.runsCompleted"] = 0
    await col(AUTO_CONFIGS).update_one(
        {"_id": acfg["_id"]},
        {"$set": state_set},
    )
    await _log_activity(
        user_id, bot_run_id, "auto_session_started",
        f"Auto {sess_name} session started (key={sess_key})",
        meta={"session": sess_name, "sessionKey": sess_key, "accountMode": account_type, "stake": params["stakeAmount"]},
    )
    if cfg_doc:
        try:
            from report_store import ensure_launch_report

            await ensure_launch_report(user, cfg_doc)
        except Exception as exc:  # noqa: BLE001
            log.warning("auto-bot launch report failed: %s", exc)


async def _apply_logic(bot_cfg: dict, sess: dict, logic: dict) -> None:
    """Point the live config at a different stake logic (rotation)."""
    params = _logic_params(sess, logic, list(config.trading_symbols))
    await col(BOT_CONFIGS).update_one(
        {"_id": bot_cfg["_id"]},
        {
            "$set": {
                "stakeAmount": params["stakeAmount"],
                "riskLimits": params["riskLimits"],
                "selectedInstruments": params["selectedInstruments"],
                "martingale": params["martingale"],
                "updatedAt": _now_utc(),
            }
        },
    )


async def _tp_sl_breached(sess: dict, logic_index: int, pnl: Decimal) -> Optional[str]:
    logics = _logics(sess)
    if not (0 <= logic_index < len(logics)):
        return None
    logic = logics[logic_index]
    tp = logic.get("takeProfit")
    sl = logic.get("stopLoss")
    if tp is not None and pnl >= Decimal(str(tp)):
        return "take_profit"
    if sl is not None and pnl <= -Decimal(str(sl)):
        return "stop_loss"
    return None


async def _process_one(acfg: dict) -> None:
    user_id = acfg.get("userId")
    try:
        user_oid = ObjectId(user_id)
    except Exception:
        return
    user = await col(USERS).find_one({"_id": user_oid})
    if not user:
        return

    state = acfg.get("state") or {}
    sessions = acfg.get("sessions") or {}

    tz = _tz(acfg.get("timezone") or config.auto_bot_default_timezone)
    now_local = datetime.now(tz)
    sess_name, sess_key = _active_session(sessions, now_local)

    # Per-session account mode: 'demo' sessions need demoBotActivated,
    # 'live' sessions need an unexpired liveBot subscription.
    current_mode = "live"
    if sess_name is not None:
        sess_cfg = sessions.get(sess_name) or {}
        current_mode = "demo" if sess_cfg.get("accountMode") == "demo" else "live"

    if current_mode == "demo":
        subscribed = bool(user.get("demoBotActivated"))
    else:
        expires = _as_utc((user.get("liveBot") or {}).get("expiresAt"))
        subscribed = bool(expires and expires > _now_utc())

    if not subscribed:
        if state.get("activeSession"):
            await _finalize_session(acfg, user, "subscription_expired")
        return

    if sess_name is None or sess_key is None:
        if state.get("activeSession"):
            await _finalize_session(acfg, user, "session_end")
        return

    sess = sessions.get(sess_name) or {}
    logics = _logics(sess)
    max_runs = int(sess.get("maxRuns") or 1)

    if state.get("sessionKey") != sess_key:
        # Window just opened (or a different session began).
        if state.get("activeSession"):
            await _finalize_session(acfg, user, "session_end")
            acfg = await col(AUTO_CONFIGS).find_one({"_id": acfg["_id"]}) or acfg
            state = acfg.get("state") or {}
        # Cooldown between sessions — gives the worker time to settle reports,
        # process results and cool down before the next window's run starts.
        cooldown = _as_utc(state.get("cooldownUntil"))
        if cooldown and cooldown > _now_utc():
            return
        if logics and max_runs > 0:
            await _start_session(acfg, user, sess_name, sess_key, sess, current_mode, reset_runs=True)
        return

    # Continuing session.
    account_type = state.get("accountMode") or current_mode
    bot_run_id = state.get("botRunId")

    if not bot_run_id:
        # The previous run for this window finished (TP/SL, manual stop...).
        # Start the next run if the user allows repeats and cooldown passed.
        if not logics:
            return
        runs_done = int(state.get("runsCompleted") or 0)
        if runs_done >= max_runs:
            return  # all allowed runs for this window are done
        cooldown = _as_utc(state.get("cooldownUntil"))
        if cooldown and cooldown > _now_utc():
            return
        await _start_session(acfg, user, sess_name, sess_key, sess, account_type, reset_runs=False)
        return

    if not logics:
        return
    bot_cfg = await col(BOT_CONFIGS).find_one({"userId": user_id, "accountMode": account_type})

    if not bot_cfg or bot_cfg.get("botRunId") != bot_run_id:
        # Our run doc is gone or was replaced.
        if bot_cfg and bot_cfg.get("status") == "active":
            return  # manual run owns the slot — leave it alone
        # Recreate our run under the same botRunId.
        logic_index = int(state.get("logicIndex") or 0) % len(logics)
        params = _logic_params(sess, logics[logic_index], list(config.trading_symbols))
        now = _now_utc()
        await col(BOT_CONFIGS).update_one(
            {"userId": user_id, "accountMode": account_type},
            {
                "$set": {
                    **params,
                    "status": "active",
                    "botRunId": bot_run_id,
                    "autoManaged": True,
                    "autoSession": sess_key,
                    "startedAt": now,
                    "stoppedAt": None,
                    "pausedAt": None,
                    "lastHeartbeat": now,
                    "martingaleLossStreak": 0,
                    "updatedAt": now,
                },
                "$setOnInsert": {"userId": user_id, "accountMode": account_type, "createdAt": now},
            },
            upsert=True,
        )
        return

    status = bot_cfg.get("status")
    if status == "paused":
        return  # explicit user pause wins for this cycle

    settled = await _settled_count(user_id, bot_run_id, account_type)
    logic_index = int(state.get("logicIndex") or 0)

    if status != "active":
        # Our run was stopped externally (TP/SL rule, manual stop, error...).
        pnl = await _session_pnl(user_oid, bot_run_id, account_type)
        breached = await _tp_sl_breached(sess, logic_index, pnl)
        if breached:
            await _finalize_session(acfg, user, breached)
        elif await _completion_report_exists(user_id, account_type, bot_run_id):
            # Stopped by something that already reported (e.g. manual stop) — end quietly.
            await _clear_state(acfg, reason="externally_stopped", trades=settled, runs=int(state.get("runsCompleted") or 0) + 1)
        else:
            # Stopped without a report — treat as session over to avoid flapping.
            await _finalize_session(acfg, user, "session_end", send_report=settled > 0)
        return

    # Active and ours: rotate stake logic per settled trade. The run ends
    # only on session TP/SL, window close, or manual stop — no trade cap.
    if settled > int(state.get("tradesCompleted") or 0):
        new_index = settled % len(logics)
        if new_index != logic_index:
            await _apply_logic(bot_cfg, sess, logics[new_index])
            await _log_activity(
                user_id, bot_run_id, "auto_logic_rotated",
                f"Stake logic rotated to #{new_index + 1} after {settled} settled trades",
                meta={"logicIndex": new_index, "settledTrades": settled},
            )
        await col(AUTO_CONFIGS).update_one(
            {"_id": acfg["_id"]},
            {"$set": {"state.tradesCompleted": settled, "state.logicIndex": new_index, "updatedAt": _now_utc()}},
        )
        logic_index = new_index


async def process_auto_bots() -> None:
    if not config.auto_bot_enabled:
        return
    docs = await col(AUTO_CONFIGS).find({"enabled": True}).to_list(length=MAX_CONFIGS_PER_CYCLE)
    for acfg in docs:
        try:
            await _process_one(acfg)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            log.exception("auto-bot processing failed for %s: %s", acfg.get("userId"), exc)


async def auto_bot_engine_loop() -> None:
    """Main loop for scheduled auto sessions."""
    while True:
        try:
            await process_auto_bots()
            set_status("auto_bot", lastCycleAt=_now_utc().isoformat())
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            log.exception("Auto bot cycle failed: %s", exc)
            set_status("auto_bot", lastError=str(exc))
        await asyncio.sleep(config.auto_bot_loop_sec)
