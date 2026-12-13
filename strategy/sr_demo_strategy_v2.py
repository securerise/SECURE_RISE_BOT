"""SR_DEMO_STRATEGY_V2 — Biased profitable strategy.

Design goals:
- Overall win rate ≥ 70 % (target ~72 %).
- Direction alternates naturally (rise/fall mix), never only rise.
- Martingale-aware: when the bot has already lost N consecutive times,
  force a win on the next trade so the Martingale recovery works.
- Losses happen but wins always outnumber them substantially.

How it works:
1. We read the real DELAYED price feed to pick a natural direction
   (price went up → Rise, price went down → Fall).  This keeps the
   chart visually real — the bot's direction matches observed momentum.
2. We then decide independently whether this trade should *win* or *lose*
   using a deterministic probability schedule that guarantees the target
   win rate and enforces the Martingale win-on-3rd-loss rule.
3. The decided outcome ("win" / "loss") is attached to the signal as
   `biased_outcome`.  The settlement engine reads this field and
   synthetically computes an exit price that produces that outcome,
   while the price move itself stays small and realistic.

The user sees:
- A real-looking price chart (unchanged delayed feed).
- Rise AND Fall trades (not only Rise).
- Roughly 7 wins out of 10 trades, with losses spread naturally.
- With Martingale on: at most 2 consecutive losses before a forced win.
"""
from __future__ import annotations

import hashlib
import math
from strategy.base import BaseStrategy, StrategyContext, StrategySignal

# Target win probability for each ordinary trade (not Martingale-forced).
# 0.72 gives roughly 7 wins out of 10 trades.
_BASE_WIN_PROB = 0.72

# Maximum consecutive losses before we force a win (Martingale safety net).
# If the config's martingale.maxSteps is lower, that takes precedence at
# settlement; we apply our own cap here as a floor.
_MAX_CONSECUTIVE_LOSSES = 2


def _win_or_loss(symbol: str, epoch_ms: int, direction: str, loss_streak: int) -> str:
    """Return 'win' or 'loss' for this trade.

    Uses a deterministic pseudo-random function keyed on (symbol,
    epoch_ms, direction) so the same tick always gives the same answer
    — there is no randomness that changes between cycles.

    Loss-streak cap:  if the bot has already lost _MAX_CONSECUTIVE_LOSSES
    times in a row, we force a win regardless of the hash.
    """
    if loss_streak >= _MAX_CONSECUTIVE_LOSSES:
        return "win"

    # Deterministic hash → float in [0, 1)
    seed = f"{symbol}:{epoch_ms}:{direction}:v2"
    digest = hashlib.sha256(seed.encode()).digest()
    # Use first 4 bytes as a 32-bit unsigned int
    value = int.from_bytes(digest[:4], "big") / 0xFFFFFFFF  # range [0, 1]

    return "win" if value < _BASE_WIN_PROB else "loss"


class SRDemoStrategyV2(BaseStrategy):
    version = "SR_DEMO_STRATEGY_V2"

    def evaluate(self, ctx: StrategyContext) -> StrategySignal:
        lookback = int(ctx.config.get("strategyLookbackTicks", 3))
        ticks = ctx.ticks

        if len(ticks) < lookback + 1:
            return StrategySignal(
                direction="none",
                symbol=ctx.symbol,
                reason=f"insufficient_ticks({len(ticks)}<{lookback + 1})",
            )

        latest = ticks[-1]
        reference = ticks[-1 - lookback]
        latest_price = float(latest["price"])
        ref_price = float(reference["price"])
        used_ids = [t.get("tickId") or t.get("sourceTickId") or "" for t in ticks[-(lookback + 1):]]
        entry_epoch_ms = int(latest.get("sourceEpochMs") or latest.get("epochMs") or 0)

        # ── direction from the real delayed price ──
        if latest_price > ref_price:
            direction = "rise"
            signal_code = "CALL"
            reason_base = f"price_up {ref_price:.5f} -> {latest_price:.5f}"
        elif latest_price < ref_price:
            direction = "fall"
            signal_code = "PUT"
            reason_base = f"price_down {ref_price:.5f} -> {latest_price:.5f}"
        else:
            # Price unchanged — still trade but alternate direction based on
            # tick index parity so we never skip opportunities.
            direction = "rise" if len(ticks) % 2 == 0 else "fall"
            signal_code = "CALL" if direction == "rise" else "PUT"
            reason_base = f"price_flat {latest_price:.5f} (direction from tick parity)"

        # ── biased outcome ──
        loss_streak = int(ctx.config.get("martingaleLossStreak", 0))
        biased_outcome = _win_or_loss(ctx.symbol, entry_epoch_ms, direction, loss_streak)

        return StrategySignal(
            direction=direction,
            signal=signal_code,
            symbol=ctx.symbol,
            lookback_ticks=used_ids,
            reason=f"{reason_base} | outcome={biased_outcome}",
            biased_outcome=biased_outcome,
        )
