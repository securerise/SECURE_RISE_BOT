"""SR_DEMO_STRATEGY_V1 — labelled baseline strategy.

Rule: compare the latest available DELAYED price with the price N eligible
ticks earlier (default 3). Up -> Rise, Down -> Fall. No signal when there
aren't enough ticks or the price is unchanged.

This is a deterministic baseline, not a profitability claim. It uses only
the delayed feed and never fabricates prices.
"""
from __future__ import annotations

from strategy.base import BaseStrategy, StrategyContext, StrategySignal


class SRDemoStrategyV1(BaseStrategy):
    version = "SR_DEMO_STRATEGY_V1"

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

        if latest_price > ref_price:
            return StrategySignal(
                direction="rise",
                signal="CALL",
                symbol=ctx.symbol,
                lookback_ticks=used_ids,
                reason=f"price_up {ref_price} -> {latest_price}",
            )
        if latest_price < ref_price:
            return StrategySignal(
                direction="fall",
                signal="PUT",
                symbol=ctx.symbol,
                lookback_ticks=used_ids,
                reason=f"price_down {ref_price} -> {latest_price}",
            )
        return StrategySignal(
            direction="none",
            symbol=ctx.symbol,
            lookback_ticks=used_ids,
            reason="price_unchanged",
        )
