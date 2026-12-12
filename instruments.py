"""Dynamic instrument discovery via Deriv active_symbols.

Eligible = standard Volatility Indices and similar synthetic markets.
Excluded = every 1-second index (symbol contains '1HZ' or name contains
'1 Second'). Nothing is hardcoded — the catalogue is refreshed periodically.
"""
from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any

from config import config
from database import col
from deriv_client import DerivClient
from logging_config import get_logger

log = get_logger("instruments")

# We ONLY trade standard Volatility Indices (the ~2-second tick ones like
# Volatility 10/25/50/75/100 Index). Everything else — Boom/Crash, Jump,
# Step, Range Break, Digits, Bear/Bull — is excluded, as are all 1-second
# variants (symbols like 1HZ* or names containing "1s"/"1 Second").
_EXCLUDE_PATTERNS = [
    re.compile(r"1HZ", re.IGNORECASE),          # 1-second volatility indices
    re.compile(r"1\s*s(ec)?\b", re.IGNORECASE),# "(1s)" style names
    re.compile(r"1\s*second", re.IGNORECASE),  # "... 1 Second Index"
]


def is_eligible_symbol(symbol: str, display_name: str) -> bool:
    """True only for standard (non-1s) Volatility Indices."""
    if any(p.search(symbol) for p in _EXCLUDE_PATTERNS):
        return False
    if any(p.search(display_name) for p in _EXCLUDE_PATTERNS):
        return False
    return "volatility" in display_name.lower()


def market_category(display_name: str) -> str:
    name = display_name.lower()
    if "volatility" in name:
        return "volatility_index"
    if "boom" in name or "crash" in name:
        return "boom_crash"
    if "jump" in name or "step" in name or "range" in name:
        return "special_index"
    if "digit" in name:
        return "digit"
    return "synthetic"


def _sym_of(s: dict) -> str:
    # Legacy API uses "symbol"; new Options API uses "underlying_symbol"
    return s.get("symbol") or s.get("underlying_symbol") or ""


def _name_of(s: dict, symbol: str) -> str:
    return (
        s.get("display_name")
        or s.get("underlying_symbol_name")
        or s.get("name")
        or symbol
    )


async def fetch_active_symbols(client: DerivClient) -> list[dict[str, Any]]:
    resp = await client.request({"active_symbols": "brief"})
    return resp.get("active_symbols", [])


async def refresh_instruments(client: DerivClient) -> list[dict[str, Any]]:
    """Discover eligible instruments and upsert them into MongoDB.

    Only symbols listed in TRADING_SYMBOLS are active; every other eligible
    Volatility Index is kept in the catalogue flagged pending/inactive so it
    can be enabled later without rediscovery.
    """
    symbols = await fetch_active_symbols(client)
    trading = set(config.trading_symbols)
    eligible: list[dict[str, Any]] = []
    for s in symbols:
        symbol = _sym_of(s)
        name = _name_of(s, symbol)
        if not symbol or not is_eligible_symbol(symbol, name):
            continue
        active = symbol.upper() in trading
        doc = {
            "symbol": symbol,
            "displayName": name,
            "marketCategory": market_category(name),
            "exchangeIsSynthetic": bool(s.get("exchange_is_synthetic", True)),
            "pip": s.get("pip") or s.get("pip_size"),
            "submarket": s.get("submarket"),
            "pending": not active,
            "inactive": not active,
            "updatedAt": datetime.now(timezone.utc),
        }
        await col("market_instruments").update_one(
            {"symbol": symbol}, {"$set": doc}, upsert=True
        )
        if active:
            eligible.append(doc)

    # Mark anything no longer returned as inactive
    discovered = {
        _sym_of(s)
        for s in symbols
        if _sym_of(s) and is_eligible_symbol(_sym_of(s), _name_of(s, _sym_of(s)))
    }
    await col("market_instruments").update_many(
        {"symbol": {"$nin": list(discovered)}},
        {"$set": {"inactive": True, "updatedAt": datetime.now(timezone.utc)}},
    )
    log.info(
        "Instrument catalogue refreshed: %d trading, %d pending",
        len(eligible),
        len(discovered) - len(eligible),
    )
    return eligible


async def get_eligible_symbols() -> list[str]:
    docs = await col("market_instruments").find(
        {"inactive": {"$ne": True}}, {"symbol": 1, "_id": 0}
    ).to_list(length=None)
    return [d["symbol"] for d in docs]
