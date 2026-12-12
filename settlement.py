"""Contract settlement.

A contract settles when a DELAYED tick arrives with sourceEpochMs >=
expiresAtEpochMs. The exit price is that tick's price. Outcome:
  rise -> won if exit > entry, lost if exit <= entry? Deriv Rise/Fall:
  "Rise" wins if exit price is STRICTLY ABOVE entry; ties are losses.
  "Fall" wins if exit price is STRICTLY BELOW entry; ties are losses.
We implement equal-price = loss (documented conservative choice).
"""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

from database import col
from logging_config import get_logger
from status import set_status

log = get_logger("settlement")

COLLECTION = "bot_transactions"


def determine_outcome(direction: str, entry: Decimal, exit_: Decimal) -> str:
    if direction == "rise":
        return "won" if exit_ > entry else "lost"
    return "won" if exit_ < entry else "lost"


async def settle_contract(contract: dict, exit_tick: dict) -> dict:
    """Settle one open contract against an exit tick. Idempotent via
    status transition open -> settled (only one writer wins)."""
    entry = Decimal(str(contract["entryPrice"]))
    exit_price = Decimal(str(exit_tick["price"]))
    outcome = determine_outcome(contract["direction"], entry, exit_price)
    stake = Decimal(str(contract.get("stakeDecimal") or contract["stake"]))

    now = datetime.now(timezone.utc)
    if outcome == "won":
        actual_payout = Decimal(str(contract["potentialPayout"]))
        profit = actual_payout - stake
    else:
        actual_payout = Decimal("0")
        profit = -stake

    result = await col(COLLECTION).update_one(
        {"_id": contract["_id"], "status": "open"},
        {
            "$set": {
                "exitPrice": float(exit_price),
                "exitEpoch": int(exit_tick.get("sourceEpoch") or exit_tick.get("epoch") or 0),
                "exitEpochMs": int(exit_tick.get("sourceEpochMs") or exit_tick.get("epochMs") or 0),
                "exitTickId": exit_tick.get("tickId") or exit_tick.get("sourceTickId"),
                "actualPayout": float(actual_payout),
                "profitLoss": float(profit),
                "outcome": outcome,
                "status": "settled",
                "settledAt": now,
            }
        },
    )
    if result.modified_count == 0:
        return contract  # already settled elsewhere

    settled = dict(contract)
    settled.update(
        outcome=outcome,
        status="settled",
        exitPrice=float(exit_price),
        actualPayout=float(actual_payout),
        profitLoss=float(profit),
        settledAt=now,
    )
    return settled
