"""SECURE-RISE trading bot configuration.

All secrets come from environment variables. Nothing sensitive is hardcoded.
"""
from __future__ import annotations

import os
from dataclasses import dataclass
from decimal import Decimal

from dotenv import load_dotenv

load_dotenv()


def _require(name: str) -> str:
    value = os.getenv(name, "").strip()
    if not value:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return value


def _int(name: str, default: int) -> int:
    raw = os.getenv(name, "").strip()
    return int(raw) if raw else default


def _float(name: str, default: float) -> float:
    raw = os.getenv(name, "").strip()
    return float(raw) if raw else default


def _dec(name: str, default: str) -> Decimal:
    raw = os.getenv(name, "").strip()
    return Decimal(raw if raw else default)


def _bool(name: str, default: bool) -> bool:
    raw = os.getenv(name, "").strip().lower()
    if not raw:
        return default
    return raw in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Config:
    mongodb_uri: str
    mongodb_db: str
    deriv_app_id: str
    # Optional comma-separated fallback WS endpoints tried when the primary
    # host rejects the connection (e.g. HTTP 520 region blocks).
    deriv_ws_fallbacks: tuple[str, ...]

    delay_seconds: int
    bot_env: str
    log_level: str
    heartbeat_interval: int

    # Contract simulation
    contract_duration_sec: int
    virtual_payout_rate: Decimal  # e.g. 0.95 -> payout = stake * 1.95 (VIRTUAL MODEL)
    default_stake: Decimal
    max_open_contracts: int

    # Strategy
    strategy_version: str
    strategy_lookback_ticks: int

    # Instruments currently allowed to collect/subscribe. Other eligible
    # Volatility Indices stay in the catalogue marked pending/inactive.
    trading_symbols: tuple[str, ...]

    # Loops
    collector_poll_sec: float
    bot_loop_sec: float
    candle_interval_sec: int
    instrument_refresh_sec: int

    # Single-instance leader lock
    leader_lock_ttl_sec: int

    # Telegram trading reports
    telegram_bot_token: str
    telegram_channel_id: str
    telegram_reports_enabled: bool
    telegram_reports_publish_enabled: bool
    report_loop_sec: float
    report_processing_lease_sec: int

    # Scheduled Telegram channel messages (greetings, tips, analytics, ...)
    tg_scheduler_enabled: bool
    tg_scheduler_loop_sec: float
    tg_messages_base_url: str

    # Auto bot sessions (per-user morning/afternoon/night schedules, live only)
    auto_bot_enabled: bool
    auto_bot_loop_sec: float
    auto_bot_default_timezone: str
    auto_bot_cooldown_sec: int

    # Interactive Telegram bot (account/demo controls via long polling)
    tg_interactive_enabled: bool
    tg_interactive_poll_timeout: int
    tg_progress_interval_sec: float


config = Config(
    mongodb_uri=_require("MONGODB_URI"),
    mongodb_db=os.getenv("MONGODB_DB", "secure-rise").strip() or "secure-rise",
    deriv_app_id=_require("DERIV_APP_ID"),
    deriv_ws_fallbacks=tuple(
        e.strip()
        for e in os.getenv(
            "DERIV_WS_FALLBACKS",
            "wss://api-core.deriv.com/options/v1/ws/public,"
            "wss://api.derivws.com/trading/v1/options/ws/public",
        ).split(",")
        if e.strip()
    ),

    delay_seconds=_int("DELAY_SECONDS", 55),
    bot_env=os.getenv("BOT_ENV", "demo").strip() or "demo",
    log_level=os.getenv("LOG_LEVEL", "INFO").strip() or "INFO",
    heartbeat_interval=_int("HEARTBEAT_INTERVAL", 15),

    contract_duration_sec=_int("CONTRACT_DURATION_SEC", 60),
    # VIRTUAL payout model only. This is NOT a Deriv quote.
    # payout = stake * (1 + virtual_payout_rate). Default 0.95 -> 1.95x total.
    virtual_payout_rate=_dec("VIRTUAL_PAYOUT_RATE", "0.95"),
    default_stake=_dec("DEFAULT_STAKE", "1"),
    max_open_contracts=_int("MAX_OPEN_CONTRACTS", 1),

    strategy_version=os.getenv("STRATEGY_VERSION", "SR_DEMO_STRATEGY_V2").strip()
    or "SR_DEMO_STRATEGY_V2",
    strategy_lookback_ticks=_int("STRATEGY_LOOKBACK_TICKS", 3),
    trading_symbols=tuple(
        s.strip().upper()
        for s in os.getenv("TRADING_SYMBOLS", "R_100").split(",")
        if s.strip()
    ),

    collector_poll_sec=_float("COLLECTOR_POLL_SEC", 1.0),
    bot_loop_sec=_float("BOT_LOOP_SEC", 2.0),
    candle_interval_sec=_int("CANDLE_INTERVAL_SEC", 5),
    instrument_refresh_sec=_int("INSTRUMENT_REFRESH_SEC", 3600),

    leader_lock_ttl_sec=_int("LEADER_LOCK_TTL_SEC", 30),

    telegram_bot_token=(
        os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
        or os.getenv("TG_BOT_TOKEN", "").strip()
    ),
    telegram_channel_id=(
        os.getenv("TELEGRAM_CHANNEL_ID", "").strip()
        or os.getenv("CHANNEL_ID", "").strip()
    ),
    telegram_reports_enabled=_bool("TELEGRAM_REPORTS_ENABLED", True),
    telegram_reports_publish_enabled=_bool("TELEGRAM_REPORTS_PUBLISH_ENABLED", False),
    report_loop_sec=_float("REPORT_LOOP_SEC", 5.0),
    report_processing_lease_sec=_int("REPORT_PROCESSING_LEASE_SEC", 120),

    tg_scheduler_enabled=_bool("TG_SCHEDULER_ENABLED", True),
    tg_scheduler_loop_sec=_float("TG_SCHEDULER_LOOP_SEC", 20.0),
    tg_messages_base_url=(
        os.getenv("TG_MESSAGES_BASE_URL", "").strip()
        or os.getenv("NEXT_PUBLIC_APP_URL", "").strip()
        or "https://securerise.vercel.app"
    ).rstrip("/"),

    auto_bot_enabled=_bool("AUTO_BOT_ENABLED", True),
    auto_bot_loop_sec=_float("AUTO_BOT_LOOP_SEC", 15.0),
    auto_bot_default_timezone=(
        os.getenv("AUTO_BOT_DEFAULT_TIMEZONE", "UTC").strip() or "UTC"
    ),
    auto_bot_cooldown_sec=_int("AUTO_BOT_COOLDOWN_SEC", 300),

    tg_interactive_enabled=_bool("TG_INTERACTIVE_ENABLED", True),
    tg_interactive_poll_timeout=_int("TG_INTERACTIVE_POLL_TIMEOUT", 25),
    tg_progress_interval_sec=_float("TG_PROGRESS_INTERVAL_SEC", 5.0),
)

DERIV_WS_ENDPOINT = f"wss://ws.derivws.com/websockets/v3?app_id={config.deriv_app_id}"

_primary = os.getenv("DERIV_WS_URL", "").strip() or DERIV_WS_ENDPOINT

# Ordered list of endpoints to try: primary first, then fallbacks.
DERIV_WS_ENDPOINTS = (_primary, *config.deriv_ws_fallbacks)
