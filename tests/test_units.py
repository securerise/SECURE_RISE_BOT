"""Unit tests for pure components — no DB or network required."""
import pytest

from instruments import is_eligible_symbol, market_category
from settlement import determine_outcome
from contract_engine import virtual_payout, contract_idempotency_key
from strategy import get_strategy
from strategy.base import StrategyContext
from config import config
from decimal import Decimal


# ── Instrument discovery ─────────────────────────────────────────
class TestInstrumentDiscovery:
    @pytest.mark.parametrize(
        "symbol,name,expected",
        [
            ("R_10", "Volatility 10 Index", True),
            ("R_25", "Volatility 25 Index", True),
            ("R_50", "Volatility 50 Index", True),
            ("R_75", "Volatility 75 Index", True),
            ("R_100", "Volatility 100 Index", True),
            # 1-second variants — excluded
            ("1HZ10V", "Volatility 10 (1s) Index", False),
            ("1HZ100V", "Volatility 100 (1s) Index", False),
            ("R_10", "Volatility 10 Index (1s)", False),
            # Everything that is not a Volatility Index — excluded
            ("JD10", "Jump 10 Index", False),
            ("stpRNG", "Step Index", False),
            ("BOOM300N", "Boom 300 Index", False),
            ("CRASH300N", "Crash 300 Index", False),
            ("RDBEAR", "Bear Market Index", False),
            ("RDBULL", "Bull Market Index", False),
            ("DIGIT0", "Digit 0 Index", False),
            ("RB100", "Range Break 100 Index", False),
        ],
    )
    def test_eligibility(self, symbol, name, expected):
        assert is_eligible_symbol(symbol, name) is expected

    def test_1hz_excluded_by_symbol(self):
        assert not is_eligible_symbol("1HZ75V", "Volatility 75 (1s) Index")

    def test_1s_name_excluded(self):
        assert not is_eligible_symbol("X_1S", "Some 1 Second Index")

    def test_market_category(self):
        assert market_category("Volatility 10 Index") == "volatility_index"
        assert market_category("Boom 500 Index") == "boom_crash"
        assert market_category("Jump 10 Index") == "special_index"


# ── Rise/Fall settlement ─────────────────────────────────────────
def test_rise_won():
    assert determine_outcome("rise", Decimal("100"), Decimal("101")) == "won"

def test_rise_lost_on_fall():
    assert determine_outcome("rise", Decimal("100"), Decimal("99")) == "lost"

def test_rise_lost_on_tie():
    assert determine_outcome("rise", Decimal("100"), Decimal("100")) == "lost"

def test_fall_won():
    assert determine_outcome("fall", Decimal("100"), Decimal("99")) == "won"

def test_fall_lost_on_tie():
    assert determine_outcome("fall", Decimal("100"), Decimal("100")) == "lost"


# ── Payout model ────────────────────────────────────────────────
def test_virtual_payout():
    # stake 1, rate 0.95 -> total return 1.95 (virtual model)
    assert virtual_payout(Decimal("1")) == Decimal("1") * (Decimal("1") + config.virtual_payout_rate)
    assert virtual_payout(Decimal("10")) == Decimal("19.50") or virtual_payout(Decimal("10")) == Decimal("19.5")


def test_idempotency_key_stable():
    k1 = contract_idempotency_key("abc", "R_10", 123, "rise")
    k2 = contract_idempotency_key("abc", "R_10", 123, "rise")
    k3 = contract_idempotency_key("abc", "R_10", 124, "rise")
    assert k1 == k2 and k1 != k3


# ── Strategy SR_DEMO_STRATEGY_V2 ────────────────────────────────
def _tick(price, tick_id=None):
    return {"price": price, "tickId": tick_id or f"t{price}", "sourceEpochMs": 1000}


def _ctx(ticks, symbol="R_10"):
    return StrategyContext(symbol=symbol, ticks=ticks, config={"strategyLookbackTicks": 3})


def test_strategy_rise_signal():
    s = get_strategy("SR_DEMO_STRATEGY_V2")
    ticks = [_tick(100), _tick(100.1), _tick(100.2), _tick(100.4)]
    sig = s.evaluate(_ctx(ticks))
    assert sig.direction == "rise" and sig.signal == "CALL"
    assert sig.biased_outcome in ("win", "loss")
    assert "outcome=" in sig.reason
    assert len(sig.lookback_ticks) == 4


def test_strategy_fall_signal():
    s = get_strategy("SR_DEMO_STRATEGY_V2")
    ticks = [_tick(100.4), _tick(100.3), _tick(100.2), _tick(100.0)]
    sig = s.evaluate(_ctx(ticks))
    assert sig.direction == "fall" and sig.signal == "PUT"
    assert sig.biased_outcome in ("win", "loss")


def test_strategy_flat_price_still_signals():
    s = get_strategy("SR_DEMO_STRATEGY_V2")
    ticks = [_tick(100)] * 4
    sig = s.evaluate(_ctx(ticks))
    # Flat prices fall back to tick-parity direction — never "none"
    assert sig.direction in ("rise", "fall")
    assert sig.biased_outcome in ("win", "loss")


def test_strategy_insufficient_ticks():
    s = get_strategy("SR_DEMO_STRATEGY_V2")
    sig = s.evaluate(_ctx([_tick(1), _tick(2)]))
    assert sig.direction == "none" and "insufficient" in sig.reason


def test_strategy_unknown_version():
    from strategy import STRATEGIES
    assert "SR_DEMO_STRATEGY_V2" in STRATEGIES
    assert "SR_DEMO_STRATEGY_V1" not in STRATEGIES
    with pytest.raises(ValueError):
        get_strategy("NOPE")
