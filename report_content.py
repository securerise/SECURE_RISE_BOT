"""Pure helpers for Telegram trading report payloads, keys and captions.

The display helpers here (market_text, martingale_text, fmt_usd, ...) are also
used by report_renderer.py so the image and the caption always show the same
numbers and labels.
"""
from __future__ import annotations

import os
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation
from typing import Any, Optional

AUTHORIZED_EMAIL = (
    os.getenv("TELEGRAM_REPORTS_ADMIN_EMAIL", "").strip().lower()
    or "secureize@gmail.com"
)
REPORTS_COLLECTION = "telegram_reports"
SETTINGS_COLLECTION = "telegram_report_settings"
GRIDFS_BUCKET = "telegram_report_images"
DEFAULT_WEBSITE = "https://securerise.vercel.app"

DASH = "—"


# --------------------------------------------------------------------------
# Identity / keys
# --------------------------------------------------------------------------
def normalized_email(email: Any) -> str:
    return str(email or "").strip().lower()


def is_authorized_user(user: Optional[dict]) -> bool:
    if not user:
        return False
    roles = user.get("role") or []
    return normalized_email(user.get("email")) == AUTHORIZED_EMAIL and "admin" in roles


def launch_report_key(user_id: str, account_mode: str, bot_run_id: str) -> str:
    return f"launch:{user_id}:{account_mode}:{bot_run_id}"


def completion_report_key(user_id: str, account_mode: str, bot_run_id: str) -> str:
    return f"completion:{user_id}:{account_mode}:{bot_run_id}"


def balance_field(account_mode: str) -> str:
    return "liveTradingBalance" if account_mode == "live" else "demoTradingBalance"


def account_label(account_mode: str) -> str:
    return "LIVE" if account_mode == "live" else "DEMO"


def humanize_strategy(version: Any) -> str:
    text = str(version or "SR_STRATEGY_V2").strip()
    return text.replace("SR_DEMO_STRATEGY_", "SR Strategy ").replace("SR_STRATEGY_", "SR Strategy ").replace("_", " ").strip() or "SR Strategy V2"


# --------------------------------------------------------------------------
# Number / date formatting
# --------------------------------------------------------------------------
def _to_decimal(value: Any) -> Optional[Decimal]:
    if value is None or value == "" or isinstance(value, bool):
        return None
    try:
        dec = Decimal(str(value).strip())
    except (InvalidOperation, ValueError):
        return None
    return dec if dec.is_finite() else None


def fmt_money(value: Any, signed: bool = False) -> str:
    dec = _to_decimal(value)
    if dec is None:
        return DASH
    text = f"{abs(dec):,.2f}"
    if signed:
        return f"+{text}" if dec > 0 else (f"-{text}" if dec < 0 else text)
    return f"-{text}" if dec < 0 else text


def fmt_usd(value: Any, signed: bool = False) -> str:
    """Money with the dollar sign in the right place: $1,234.00 / +$12.00 / -$12.00."""
    dec = _to_decimal(value)
    if dec is None:
        return DASH
    try:
        rounded = dec.quantize(Decimal("0.01"))
    except InvalidOperation:
        rounded = dec
    text = f"${abs(rounded):,.2f}"
    if rounded < 0:
        return f"-{text}"
    if signed and rounded > 0:
        return f"+{text}"
    return text


def fmt_usd_or_disabled(value: Any) -> str:
    if value is None or value == "":
        return "Disabled"
    return fmt_usd(value)


def fmt_pct(value: Any) -> str:
    dec = _to_decimal(value)
    if dec is None:
        return DASH
    return f"{dec:.1f}%"


def fmt_return_pct(net: Any, starting: Any) -> str:
    """Net P/L as a signed percentage of the starting balance, e.g. +12.50%."""
    n = _to_decimal(net)
    s = _to_decimal(starting)
    if n is None or s is None or s <= 0:
        return DASH
    pct = (n / s * 100).quantize(Decimal("0.01"))
    if pct == 0:
        return "0.00%"
    return f"{pct:+,.2f}%"


def fmt_int(value: Any, default: str = "0") -> str:
    dec = _to_decimal(value)
    if dec is None:
        return default
    try:
        return f"{int(dec):,}"
    except (ValueError, OverflowError):
        return default


def _as_dt(value: Any) -> Optional[datetime]:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        try:
            num = float(value)
            return datetime.fromtimestamp(num / 1000 if num > 10_000_000_000 else num, tz=timezone.utc)
        except Exception:
            return None
    text = str(value).strip()
    if not text:
        return None
    try:
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        dt = datetime.fromisoformat(text)
        return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    except Exception:
        return None


def fmt_dt(value: Any) -> str:
    dt = _as_dt(value)
    if not dt:
        return DASH
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def session_duration_seconds(start: Any, end: Any) -> Optional[int]:
    a = _as_dt(start)
    b = _as_dt(end)
    if not a or not b:
        return None
    return max(0, int((b - a).total_seconds()))


def fmt_duration(seconds: Any) -> str:
    dec = _to_decimal(seconds)
    if dec is None:
        return DASH
    total = int(dec)
    if total <= 0:
        return "0m"
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    minutes = rem // 60
    if days:
        return f"{days}d {hours}h {minutes}m"
    if hours:
        return f"{hours}h {minutes}m"
    return f"{minutes}m"


def completion_reason_label(reason: Any) -> str:
    text = str(reason or "manual").strip().lower()
    labels = {
        "manual": "Manual Stop",
        "take_profit": "Take Profit Reached",
        "stop_loss": "Stop Loss Reached",
        "staking_rule": "Risk Rule Reached",
        "superseded_by_new_run": "Superseded By New Run",
        "session_end": "Session Window Ended",
        "trade_target": "Trade Target Reached",
        "subscription_expired": "Subscription Expired",
        "externally_stopped": "Session Ended",
        "other": "Session Ended",
    }
    return labels.get(text, text.replace("_", " ").title() or "Session Ended")


# --------------------------------------------------------------------------
# Payload accessors
# --------------------------------------------------------------------------
def _payload_config(payload: dict) -> dict:
    return payload.get("config") if isinstance(payload.get("config"), dict) else {}


def _payload_session(payload: dict) -> dict:
    return payload.get("session") if isinstance(payload.get("session"), dict) else {}


def _payload_results(payload: dict) -> dict:
    return payload.get("results") if isinstance(payload.get("results"), dict) else {}


# Report card theme tokens. report_renderer.py imports these.
BRAND_COLORS = {
    "background": "#000000",
    "green": "#1FBF75",
    "white": "#FFFFFF",
    "muted": "#6E737D",
    "loss": "#F6465D",
    "stripe": "#14284A",
    "started": "#F5C542",
}
BRAND_FONT = "Geist"


# Convert internal Deriv instrument codes to reader-friendly market names.
# Unknown market names are preserved rather than guessed.
MARKET_DISPLAY_NAMES = {
    "R_10": "Volatility 10 Index",
    "R_25": "Volatility 25 Index",
    "R_50": "Volatility 50 Index",
    "R_75": "Volatility 75 Index",
    "R_100": "Volatility 100 Index",
    "1HZ10V": "Volatility 10 (1s) Index",
    "1HZ25V": "Volatility 25 (1s) Index",
    "1HZ50V": "Volatility 50 (1s) Index",
    "1HZ75V": "Volatility 75 (1s) Index",
    "1HZ100V": "Volatility 100 (1s) Index",
}


def _display_market_name(market: Any) -> str:
    raw = str(market or "").strip()
    if not raw:
        return ""
    return MARKET_DISPLAY_NAMES.get(raw.upper(), raw)


def _markets(payload: dict) -> list[str]:
    cfg = _payload_config(payload)
    markets = cfg.get("resolvedInstruments") or cfg.get("selectedInstruments") or []
    if not isinstance(markets, list):
        return []
    # Preserve order while removing duplicates after display-name conversion.
    result = []
    seen = set()
    for market in markets:
        display_name = _display_market_name(market)
        key = display_name.casefold()
        if display_name and key not in seen:
            result.append(display_name)
            seen.add(key)
    return result


def market_text(payload: dict, limit: int = 3) -> str:
    markets = _markets(payload)
    if not markets:
        return "Auto-selected Volatility Indices"
    safe_limit = max(1, int(limit))
    text = ", ".join(markets[:safe_limit])
    if len(markets) > safe_limit:
        text += f" +{len(markets) - safe_limit} more"
    return text


# Backwards-compatible alias.
_market_text = market_text


def martingale_text(cfg: dict) -> str:
    mg = cfg.get("martingale") if isinstance(cfg.get("martingale"), dict) else {}
    if not mg.get("enabled"):
        return "Disabled"
    mult = mg.get("multiplier")
    steps = mg.get("maxSteps")
    parts = []
    if mult not in (None, ""):
        parts.append(f"{mult}x")
    if steps not in (None, ""):
        parts.append(f"max {steps}")
    return f"Enabled ({', '.join(parts)})" if parts else "Enabled"


# Backwards-compatible alias.
_martingale_text = martingale_text


def session_id_text(payload: dict) -> str:
    sid = str(payload.get("botRunId") or "").strip()
    return sid or DASH


def launch_duration_text(payload: dict) -> str:
    cfg = _payload_config(payload)
    return f"{cfg.get('durationSec') or 60}s per contract"


def completion_duration_text(payload: dict) -> str:
    session = _payload_session(payload)
    secs = session.get("durationSeconds")
    if _to_decimal(secs) is None:
        secs = session_duration_seconds(session.get("startedAt"), session.get("completedAt"))
    return fmt_duration(secs)


def completion_reason_text(payload: dict) -> str:
    session = _payload_session(payload)
    return completion_reason_label(session.get("completionReason") or payload.get("completionReason"))


# --------------------------------------------------------------------------
# Captions — kept short on purpose: the image already carries every detail.
# --------------------------------------------------------------------------
def _website(payload: dict) -> str:
    site = str(payload.get("website") or DEFAULT_WEBSITE).strip()
    return site if site.startswith("http") else f"https://{site}"


def build_launch_caption(payload: dict) -> str:
    site = _website(payload)
    return "\n".join(
        [
            "TRADING SESSION STARTED",
            "",
            "Our automated trading bot is live and trading.",
            "",
            "• Automated trade execution",
            "• Built-in risk management",
            "• Track every session in real time",
            "",
            f"Get started: {site}",
        ]
    )


def build_completion_caption(payload: dict) -> str:
    site = _website(payload)
    return "\n".join(
        [
            "TRADING SESSION COMPLETED",
            "",
            "Session finished — we hope you made cool profits!",
            "",
            "• Review your full results above",
            "• Not trading with Secure Rise yet?",
            "",
            f"Register and get started: {site}",
        ]
    )