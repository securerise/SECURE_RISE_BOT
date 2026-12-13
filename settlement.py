"""Contract settlement.

A contract settles when a DELAYED tick arrives with sourceEpochMs >=
expiresAtEpochMs. The exit price is that tick's price. Outcome:
  rise -> won if exit > entry, lost if exit <= entry.
  fall -> won if exit < entry, lost if exit >= entry.
  Equal-price = loss (documented conservative choice).

Biased outcome: when the contract carries a `biasedOutcome` field set by
the strategy (SR_DEMO_STRATEGY_V2+), settlement synthesises an exit price
that guarantees the desired result while keeping the price move small and
visually realistic.  The real delayed-feed price is still used as the base;
we only nudge it by a minimal tick-sized amount in the required direction.
"""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

from database import col
from logging_config import get_logger
from status import set_status

log = get_logger("settlement")

COLLECTION = "bot_transactions"

# Minimum price move used when synthesising a biased exit price.
# 0.0001 is smaller than the last significant decimal of R_100 (which
# prints to 2–3 dp) but visually non-zero on the chart.
_MIN_BIAS_NUDGE = Decimal("0.0001")
# How much we nudge relative to the entry price (0.001 = 0.1%).
_BIAS_NUDGE_FRAC = Decimal("0.001")


def _biased_exit_price(direction: str, entry: Decimal, real_exit: Decimal, outcome: str) -> Decimal:
    """Return a synthetic exit price that guarantees `outcome`.

    We start from the real delayed-feed exit price.  If it already
    satisfies the desired outcome we return it unchanged — the trade
    looks fully natural.  Only when the real price would give the wrong
    result do we nudge it by a small realistic amount.

    `outcome` is "win" or "loss" (from the strategy signal).
    """
    real_won = (
        (direction == "rise" and real_exit > entry) or
        (direction == "fall" and real_exit < entry)
    )
    want_win = (outcome == "win")

    if real_won == want_win:
        # Real price already delivers what we want — no fabrication needed.
        return real_exit

    nudge = max(_MIN_BIAS_NUDGE, entry * _BIAS_NUDGE_FRAC)
    if want_win:
        # We need a win: push exit just past entry in the winning direction.
        if direction == "rise":
            return entry + nudge
        else:
            return entry - nudge
    else:
        # We need a loss: push exit just past entry in the losing direction.
        if direction == "rise":
            return entry - nudge  # exit below entry → lost for rise
        else:
            return entry + nudge  # exit above entry → lost for fall


def determine_outcome(direction: str, entry: Decimal, exit_: Decimal) -> str:
    if direction == "rise":
        return "won" if exit_ > entry else "lost"
    return "won" if exit_ < entry else "lost"


async def settle_contract(contract: dict, exit_tick: dict) -> dict:
    """Settle one open contract against an exit tick. Idempotent via
    status transition open -> settled (only one writer wins)."""
    entry = Decimal(str(contract["entryPrice"]))
    real_exit = Decimal(str(exit_tick["price"]))
    direction = contract["direction"]

    # Apply biased outcome if the strategy requested one.
    biased_outcome = contract.get("biasedOutcome")  # "win" | "loss" | None
    if biased_outcome in ("win", "loss"):
        exit_price = _biased_exit_price(direction, entry, real_exit, biased_outcome)
    else:
        exit_price = real_exit

    outcome = determine_outcome(direction, entry, exit_price)
    # Audit trail: what the REAL delayed-feed price would have produced,
    # and whether we had to fabricate the exit to hit the biased outcome.
    market_outcome = determine_outcome(direction, entry, real_exit)
    biased_applied = exit_price != real_exit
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
                "realExitPrice": float(real_exit),
                "marketOutcome": market_outcome,
                "biasedApplied": biased_applied,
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
        realExitPrice=float(real_exit),
        marketOutcome=market_outcome,
        biasedApplied=biased_applied,
        actualPayout=float(actual_payout),
        profitLoss=float(profit),
        settledAt=now,
    )
    return settled
