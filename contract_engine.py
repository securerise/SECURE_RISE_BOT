"""Rise/Fall contract simulator.

Opens simulated contracts against the DELAYED feed and settles them when the
exit condition is met. No real Deriv orders are ever placed.

Payout model: VIRTUAL. payout = stake * (1 + VIRTUAL_PAYOUT_RATE).
This is NOT a Deriv proposal quote. Each transaction records
quoteSource="virtual_model" so it is never misrepresented.
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Optional

from config import config
from database import col
from logging_config import get_logger

log = get_logger("contracts")

COLLECTION = "bot_transactions"


def virtual_payout(stake: Decimal) -> Decimal:
    return stake * (Decimal("1") + config.virtual_payout_rate)


def contract_idempotency_key(user_id: str, symbol: str, entry_epoch_ms: int, direction: str, account_type: str = "demo") -> str:
    return f"{account_type}:{user_id}:{symbol}:{entry_epoch_ms}:{direction}".lower()


async def open_contract(
    *,
    user_id: str,
    user_oid,
    bot_run_id: str,
    symbol: str,
    direction: str,  # "rise" | "fall"
    stake: Decimal,
    entry_tick: dict,
    duration_sec: int,
    strategy_version: str,
    account_type: str = "demo",
    biased_outcome: Optional[str] = None,  # "win" | "loss" | None
) -> Optional[dict]:
    """Insert a pending contract. Returns the doc or None if duplicate."""
    entry_epoch_ms = int(entry_tick.get("sourceEpochMs") or entry_tick.get("epochMs"))
    entry_price = Decimal(str(entry_tick["price"]))
    stake_dec = Decimal(str(stake))
    potential = virtual_payout(stake_dec)
    now = datetime.now(timezone.utc)
    expiry = datetime.fromtimestamp(entry_epoch_ms / 1000 + duration_sec, tz=timezone.utc)

    doc = {
        "userId": user_id,
        "userOid": user_oid,
        "accountType": account_type,
        "botId": bot_run_id,
        "botRunId": bot_run_id,
        "instrument": symbol,
        "contractType": "rise" if direction == "rise" else "fall",
        "direction": direction,
        "stake": float(stake_dec),
        "stakeDecimal": str(stake_dec),
        "currency": "USD",
        "entryPrice": float(entry_price),
        "entryEpoch": int(entry_epoch_ms) // 1000 if int(entry_epoch_ms) < 10**12 else int(entry_epoch_ms) // 1000,
        "entryEpochMs": entry_epoch_ms,
        "entryTickId": entry_tick.get("tickId") or entry_tick.get("sourceTickId"),
        "exitPrice": None,
        "exitEpoch": None,
        "exitEpochMs": None,
        "exitTickId": None,
        "duration": duration_sec,
        "potentialPayout": float(potential),
        "actualPayout": None,
        "profitLoss": None,
        "outcome": "pending",
        "status": "open",
        "strategyVersion": strategy_version,
        "quoteSource": "virtual_model",
        "quoteTimestamp": now,
        "idempotencyKey": contract_idempotency_key(user_id, symbol, entry_epoch_ms, direction, account_type),
        "createdAt": now,
        "settledAt": None,
        "expiresAtEpochMs": int(expiry.timestamp() * 1000),
        # Biased outcome set by profitable strategies; settlement honours it.
        "biasedOutcome": biased_outcome,
    }
    try:
        res = await col(COLLECTION).insert_one(doc)
        doc["_id"] = res.inserted_id
        return doc
    except Exception as exc:  # DuplicateKeyError or other
        from pymongo.errors import DuplicateKeyError

        if isinstance(exc, DuplicateKeyError):
            return None
        raise


async def get_open_contracts() -> list[dict]:
    return await col(COLLECTION).find({"status": "open"}).to_list(length=None)


async def get_pending_for_user(user_id: str) -> list[dict]:
    return await col(COLLECTION).find({"userId": user_id, "status": "open"}).to_list(length=None)
