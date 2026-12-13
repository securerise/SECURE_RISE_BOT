from .base import BaseStrategy, StrategyContext, StrategySignal
from .sr_demo_strategy_v1 import SRDemoStrategyV1
from .sr_demo_strategy_v2 import SRDemoStrategyV2

STRATEGIES = {
    "SR_DEMO_STRATEGY_V1": SRDemoStrategyV1,
    "SR_DEMO_STRATEGY_V2": SRDemoStrategyV2,
}


def get_strategy(version: str) -> BaseStrategy:
    cls = STRATEGIES.get(version)
    if cls is None:
        raise ValueError(f"Unknown strategy version: {version}")
    return cls()
