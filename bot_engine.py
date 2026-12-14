"""Trading bot engine.

Polls bot_configs for active DEMO and LIVE bots, verifies eligibility from
MongoDB, runs the versioned strategy on the DELAYED feed, opens simulated
Rise/Fall contracts, settles them, and keeps the ledger consistent.

Hard rules enforced here (not trusted from the frontend):
- accountMode "demo" requires users.demoBotActivated == true and debits
  users.demoTradingBalance.
- accountMode "live" requires an unexpired users.liveBot subscription and
  debits users.liveTradingBalance.
- The two balances are never mixed.
"""
from __future__ import annotations

import asyncio
import time
import uuid
from datetime import datetime, timezone
from decimal import Decimal
from typing import Optional

from bson import ObjectId
from pymongo.errors import DuplicateKeyError

from config import config
from database import col
from contract_engine import open_contract, get_open_contracts
from ledger import debit_stake, credit_payout, record_loss_settlement
from logging_config import get_logger
from settlement import settle_contract
from status import set_status, WORKER_ID
from strategy import get_strategy
from strategy.base import StrategyContext

log = get_logger("bot_engine")

BOT_CONFIGS = "bot_configs"
TRANSACTIONS = "bot_transactions"
USERS = "users"
ACTIVITY = "bot_activity_logs"

# Symbols evaluated per active bot per cycle (cap to bound DB reads)
MAX_SYMBOLS_PER_BOT = 10
DELAYED_TICK_LOOKBACK = 10


async def log_activity(
    *, user_id: str, bot_run_id: Optional[str], kind: str, message: str, meta: Optional[dict] = None
) -> None:
    try:
        await col(ACTIVITY).insert_one(
            {
                "userId": user_id,
                "botRunId": bot_run_id,
                "kind": kind,
                "message": message,
                "meta": meta or {},
                "createdAt": datetime.now(timezone.utc),
            }
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("activity log failed: %s", exc)


async def acquire_leader_lock() -> bool:
    """Only one bot engine instance may run. Lease in worker_leases."""
    now = datetime.now(timezone.utc)
    lease = {
        "name": "bot_engine",
        "owner": WORKER_ID,
        "expiresAt": now,  # set below via ttl seconds
    }
    from datetime import timedelta

    lease["expiresAt"] = now + timedelta(seconds=config.leader_lock_ttl_sec)
    try:
        await col("worker_leases").update_one(
            {
                "name": "bot_engine",
                "$or": [
                    {"expiresAt": {"$lt": now}},
                    {"owner": WORKER_ID},
                    {"expiresAt": {"$exists": False}},
                ],
            },
            {"$set": lease},
            upsert=True,
        )
        doc = await col("worker_leases").find_one({"name": "bot_engine"})
        return bool(doc and doc.get("owner") == WORKER_ID)
    except DuplicateKeyError:
        return False  # another worker holds the lease
    except Exception as exc:  # noqa: BLE001
        log.warning("leader lock check failed: %s", exc)
        return False


async def renew_leader_lock() -> None:
    from datetime import timedelta

    await col("worker_leases").update_one(
        {"name": "bot_engine", "owner": WORKER_ID},
        {
            "$set": {
                "expiresAt": datetime.now(timezone.utc)
                + timedelta(seconds=config.leader_lock_ttl_sec)
            }
        },
    )


async def _latest_delayed_ticks(symbol: str, limit: int = DELAYED_TICK_LOOKBACK) -> list[dict]:
    return await col("delayed_market_ticks").find(
        {"symbol": symbol, "publishedAt": {"$exists": True}}
    ).sort("sourceEpochMs", -1).limit(limit).to_list(length=limit)


async def _delayed_ticks_asc(symbol: str, limit: int) -> list[dict]:
    docs = await col("delayed_market_ticks").find(
        {"symbol": symbol, "publishedAt": {"$exists": True}}
    ).sort("sourceEpochMs", -1).limit(limit).to_list(length=limit)
    return list(reversed(docs))


async def _open_contracts_for_user(user_id: str, account_type: str) -> int:
    return await col(TRANSACTIONS).count_documents(
        {"userId": user_id, "accountType": account_type, "status": "open"}
    )


async def maybe_open_trade(bot_cfg: dict, user: dict) -> None:
    user_id = str(user["_id"])
    account_type = bot_cfg.get("accountMode") or "demo"
    if account_type not in ("demo", "live"):
        account_type = "demo"
    bot_run_id = bot_cfg.get("botRunId") or str(uuid.uuid4())
    strategy_version = bot_cfg.get("strategyVersion") or config.strategy_version
    risk = bot_cfg.get("riskLimits") or {}
    max_open = int(risk.get("maxOpenContracts", config.max_open_contracts))
    stake = Decimal(str(bot_cfg.get("stakeAmount") or config.default_stake))
    duration_sec = int(risk.get("durationSec", config.contract_duration_sec))

    # Martingale: scale the stake by this run's consecutive-loss streak.
    # The streak resets on a win or when a new bot run starts.
    martingale = bot_cfg.get("martingale") or {}
    mg_streak = 0
    if martingale.get("enabled"):
        mg_streak = int(bot_cfg.get("martingaleLossStreak") or 0)
        multiplier = Decimal(str(martingale.get("multiplier") or 2))
        max_steps = int(martingale.get("maxSteps") or 3)
        steps = min(max(mg_streak, 0), max(max_steps, 0))
        stake = (stake * (multiplier ** steps)).quantize(Decimal("0.01"))

    # maxStake caps any stake, martingale-scaled or not.
    max_stake = risk.get("maxStake")
    if max_stake:
        stake = min(stake, Decimal(str(max_stake)))

    # Risk: max concurrent open contracts (per account type)
    open_count = await _open_contracts_for_user(user_id, account_type)
    if open_count >= max_open:
        return

    # Pick instruments: configured list, else first N eligible
    selected = bot_cfg.get("selectedInstruments") or []
    if not selected:
        selected = await col("market_instruments").find(
            {"inactive": {"$ne": True}}, {"symbol": 1, "_id": 0}
        ).sort("symbol", 1).limit(MAX_SYMBOLS_PER_BOT).to_list(length=MAX_SYMBOLS_PER_BOT)
        selected = [d["symbol"] for d in selected]
    if not selected:
        return

    strategy = get_strategy(strategy_version)
    lookback = int(risk.get("strategyLookbackTicks", config.strategy_lookback_ticks))

    for symbol in selected[:MAX_SYMBOLS_PER_BOT]:
        ticks = await _delayed_ticks_asc(symbol, lookback + 1)
        if len(ticks) < lookback + 1:
            continue
        ctx = StrategyContext(
            symbol=symbol,
            ticks=ticks,
            config={"strategyLookbackTicks": lookback, "martingaleLossStreak": mg_streak},
        )
        signal = strategy.evaluate(ctx)

        await log_activity(
            user_id=user_id, bot_run_id=bot_run_id, kind="strategy_decision",
            message=f"{symbol}: {signal.direction} ({signal.reason})",
            meta={
                "strategyVersion": strategy_version,
                "signal": signal.signal,
                "direction": signal.direction,
                "lookbackTicks": signal.lookback_ticks,
                "biasedOutcome": signal.biased_outcome,
                "feed": "delayed",
            },
        )

        if signal.direction == "none":
            continue

        latest = ticks[-1]
        entry_epoch_ms = int(latest.get("sourceEpochMs") or latest.get("epochMs"))

        # Debit stake first (idempotent), then open contract.
        idem = f"{account_type}:{user_id}:{symbol}:{entry_epoch_ms}:{signal.direction}:stake"
        balance_after = await debit_stake(
            user_id=user_id,
            user_oid=user["_id"],
            amount=stake,
            reference_id=f"contract:{symbol}:{entry_epoch_ms}",
            idempotency_key=idem,
            account_type=account_type,
        )
        if balance_after is None:
            await log_activity(
                user_id=user_id, bot_run_id=bot_run_id, kind="insufficient_balance",
                message=f"Insufficient {account_type} balance for stake {stake} on {symbol}",
            )
            return  # stop this cycle; balance won't recover mid-cycle

        try:
            contract = await open_contract(
                user_id=user_id,
                user_oid=user["_id"],
                bot_run_id=bot_run_id,
                symbol=symbol,
                direction=signal.direction,
                stake=stake,
                entry_tick=latest,
                duration_sec=duration_sec,
                strategy_version=strategy_version,
                account_type=account_type,
                biased_outcome=signal.biased_outcome,
            )
        except Exception as exc:  # noqa: BLE001
            log.exception("open_contract failed: %s", exc)
            contract = None

        if contract is None:
            # Duplicate contract — refund the stake we just debited.
            await credit_payout(
                user_id=user_id,
                user_oid=user["_id"],
                amount=stake,
                reference_id=f"refund:{symbol}:{entry_epoch_ms}",
                idempotency_key=f"{idem}:refund",
                account_type=account_type,
            )
            return

        await log_activity(
            user_id=user_id, bot_run_id=bot_run_id, kind="trade_opened",
            message=f"Opened {signal.direction.upper()} on {symbol} stake={stake} entry={latest['price']}",
            meta={
                "contractId": str(contract.get("_id")),
                "entryPrice": latest["price"],
                "effectiveStake": str(stake),
                "martingaleStreak": mg_streak,
            },
        )
        return  # one new contract per cycle per bot


async def settle_due_contracts() -> None:
    """Settle all open contracts whose exit tick is available on the delayed feed."""
    open_contracts = await get_open_contracts()
    for contract in open_contracts:
        symbol = contract["instrument"]
        expires_ms = int(contract.get("expiresAtEpochMs") or 0)
        if not expires_ms:
            continue
        exit_tick = await col("delayed_market_ticks").find_one(
            {
                "symbol": symbol,
                "publishedAt": {"$exists": True},
                "sourceEpochMs": {"$gte": expires_ms},
            },
            sort=[("sourceEpochMs", 1)],
        )
        if not exit_tick:
            continue
        settled = await settle_contract(contract, exit_tick)
        if settled.get("status") != "settled":
            continue

        user_oid = contract.get("userOid")
        user_id = contract.get("userId")
        account_type = contract.get("accountType") or "demo"
        stake = Decimal(str(contract.get("stakeDecimal") or contract["stake"]))
        payout = Decimal(str(settled.get("actualPayout") or 0))
        outcome = settled.get("outcome")
        ref = f"contract:{contract['_id']}"

        if outcome == "won" and payout > 0:
            await credit_payout(
                user_id=user_id, user_oid=user_oid, amount=payout,
                reference_id=ref, idempotency_key=f"{ref}:payout",
                account_type=account_type,
            )
            kind = "trade_settled"
            msg = f"Won {contract['contractType']} on {symbol}: +{payout - stake}"
        else:
            await record_loss_settlement(
                user_id=user_id, user_oid=user_oid, stake=stake,
                reference_id=ref, idempotency_key=f"{ref}:loss",
                account_type=account_type,
            )
            kind = "trade_settled"
            msg = f"Lost {contract['contractType']} on {symbol}: -{stake}"

        # Martingale: update the owning run's consecutive-loss streak.
        try:
            streak_filter = {
                "userId": user_id,
                "botRunId": contract.get("botRunId"),
                "accountMode": account_type,
                "martingale.enabled": True,
            }
            if outcome == "won":
                await col(BOT_CONFIGS).update_one(
                    streak_filter, {"$set": {"martingaleLossStreak": 0}}
                )
            else:
                await col(BOT_CONFIGS).update_one(
                    streak_filter,
                    [
                        {
                            "$set": {
                                "martingaleLossStreak": {
                                    "$min": [
                                        {
                                            "$add": [
                                                {"$ifNull": ["$martingaleLossStreak", 0]},
                                                1,
                                            ]
                                        },
                                        50,
                                    ]
                                }
                            }
                        }
                    ],
                )
        except Exception as exc:  # noqa: BLE001
            log.warning("martingale streak update failed: %s", exc)

        market_outcome = settled.get("marketOutcome")

        await log_activity(
            user_id=user_id, bot_run_id=contract.get("botRunId"), kind=kind,
            message=msg,
            meta={
                "contractId": str(contract["_id"]),
                "outcome": outcome,
                "marketOutcome": market_outcome,
                "biasedApplied": settled.get("biasedApplied"),
                "realExitPrice": settled.get("realExitPrice"),
            },
        )


async def _session_pnl(user_oid, bot_run_id: str, account_type: str) -> Decimal:
    """Realized PnL for the current bot run (settled contracts only)."""
    if not bot_run_id:
        return Decimal("0")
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


async def _stop_config(cfg: dict, message: str, kind: str = "bot_stopped", meta: Optional[dict] = None) -> None:
    """Set the bot config to stopped and write a single journal entry."""
    now = datetime.now(timezone.utc)
    await col(BOT_CONFIGS).update_one(
        {"_id": cfg["_id"]},
        {"$set": {"status": "stopped", "stoppedAt": now, "updatedAt": now}},
    )
    await log_activity(
        user_id=cfg["userId"], bot_run_id=cfg.get("botRunId"),
        kind=kind, message=message, meta=meta,
    )
    log.info("Bot %s stopped: %s", cfg["_id"], message)


async def _check_staking_rules(cfg: dict, user: dict, account_type: str) -> bool:
    """Enforce user staking rules (takeProfit / stopLoss) for this run.
    Returns True and stops the config when a limit is hit."""
    risk = cfg.get("riskLimits") or {}
    tp = risk.get("takeProfit")
    sl = risk.get("stopLoss")
    if tp is None and sl is None:
        return False
    pnl = await _session_pnl(user["_id"], cfg.get("botRunId") or "", account_type)
    hit = None
    if tp is not None and pnl >= Decimal(str(tp)):
        hit = f"Take profit reached: session PnL {pnl} >= {tp}"
    elif sl is not None and pnl <= -Decimal(str(sl)):
        hit = f"Stop loss reached: session PnL {pnl} <= -{sl}"
    if not hit:
        return False
    await _stop_config(
        cfg, f"{hit}. Bot stopped.", kind="staking_rule",
        meta={"sessionPnl": str(pnl), "takeProfit": tp, "stopLoss": sl},
    )
    # Queue the Telegram completion report (authorized admin only; idempotent).
    try:
        from report_store import ensure_completion_report

        reason = "take_profit" if "take profit" in hit.lower() else "stop_loss"
        stopped_cfg = dict(cfg)
        stopped_cfg["stoppedAt"] = datetime.now(timezone.utc)
        await ensure_completion_report(user, stopped_cfg, reason)
    except Exception as exc:  # noqa: BLE001
        log.warning("completion report enqueue failed: %s", exc)
    return True


async def process_active_bots() -> None:
    """One engine cycle: settle due contracts, then evaluate active bots."""
    await settle_due_contracts()

    configs = await col(BOT_CONFIGS).find(
        {"accountMode": {"$in": ["demo", "live"]}, "status": "active"}
    ).to_list(length=100)

    for cfg in configs:
        account_type = cfg.get("accountMode") or "demo"
        try:
            user_oid = ObjectId(cfg["userId"])
        except Exception:
            continue
        user = await col(USERS).find_one({"_id": user_oid})
        if not user:
            continue
        # Server-side eligibility per account type.
        if account_type == "live":
            live_bot = user.get("liveBot") or {}
            expires = live_bot.get("expiresAt")
            if expires is not None and expires.tzinfo is None:
                expires = expires.replace(tzinfo=timezone.utc)
            eligible = bool(expires and expires > datetime.now(timezone.utc))
            reason = "Live bot subscription not active or expired"
        else:
            eligible = bool(user.get("demoBotActivated"))
            reason = "Demo bot entitlement not activated"
        if not eligible:
            await log_activity(
                user_id=cfg["userId"], bot_run_id=cfg.get("botRunId"),
                kind="bot_rejected",
                message=reason,
            )
            continue
        # Staking rules: stop the run when TP/SL is hit.
        if await _check_staking_rules(cfg, user, account_type):
            continue
        await maybe_open_trade(cfg, user)
        await col(BOT_CONFIGS).update_one(
            {"_id": cfg["_id"]},
            {"$set": {"lastHeartbeat": datetime.now(timezone.utc)}},
        )


async def bot_engine_loop() -> None:
    """Main loop. Acquires leader lock; yields if another worker holds it."""
    while True:
        try:
            if await acquire_leader_lock():
                await renew_leader_lock()
                await process_active_bots()
                set_status("bot_engine", lastCycleAt=datetime.now(timezone.utc).isoformat())
            else:
                set_status("bot_engine", standby=True)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            log.exception("Bot engine cycle failed: %s", exc)
            set_status("bot_engine", lastError=str(exc))
        await asyncio.sleep(config.bot_loop_sec)
