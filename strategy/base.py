"""Versioned strategy interface.

Strategies are pure functions over the DELAYED tick feed. They must never
read live-source ticks or any future data. Every decision is logged with the
input tick references used.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional


@dataclass
class StrategySignal:
    direction: str  # "rise" | "fall" | "none"
    symbol: str
    signal: Optional[str] = None  # "CALL"->rise, "PUT"->fall on Deriv Rise/Fall
    lookback_ticks: list[str] = field(default_factory=list)  # tickIds used
    reason: str = ""
    # Biased outcome injected by profitable strategies ("win" | "loss" | None).
    # When set, settlement uses this to synthesise a matching exit price.
    biased_outcome: Optional[str] = None


@dataclass
class StrategyContext:
    """Everything a strategy may inspect. Delayed feed only."""
    symbol: str
    ticks: list[dict]  # delayed ticks, oldest -> newest
    config: dict


class BaseStrategy:
    version: str = "base"

    def evaluate(self, ctx: StrategyContext) -> StrategySignal:
        raise NotImplementedError
