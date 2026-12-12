"""Live tick collector: subscribes to Deriv ticks for all eligible instruments
and persists each tick to market_ticks. Starts collecting immediately after
the subscription is established — no historical backfill.
"""
from __future__ import annotations

import asyncio
import hashlib
import time
from datetime import datetime, timezone
from typing import Any

from pymongo.errors import DuplicateKeyError

from config import config
from database import col
from deriv_client import DerivClient
from instruments import get_eligible_symbols, refresh_instruments
from logging_config import get_logger
from status import set_status

log = get_logger("collector")

_active_subscriptions: dict[str, int] = {}  # symbol -> subscription req_id
_eligible_symbols: set[str] = set()  # symbols allowed to be persisted
_symbol_names: dict[str, str] = {}  # symbol -> displayName cache


def _tick_id(symbol: str, epoch: int, epoch_ms: int, quote: float) -> str:
    raw = f"{symbol}:{epoch}:{epoch_ms}:{quote}"
    return hashlib.sha256(raw.encode()).hexdigest()[:32]


async def refresh_symbol_names() -> None:
    docs = await col("market_instruments").find(
        {"inactive": {"$ne": True}}, {"symbol": 1, "displayName": 1, "_id": 0}
    ).to_list(length=None)
    _symbol_names.clear()
    _symbol_names.update({d["symbol"]: d.get("displayName", d["symbol"]) for d in docs})
    _eligible_symbols.clear()
    _eligible_symbols.update(_symbol_names.keys())


async def _on_deriv_message(msg: dict[str, Any]) -> None:
    """Handle subscription messages from Deriv (tick / ohlc)."""
    if msg.get("error"):
        log.warning("Deriv error message: %s", msg["error"])
        return

    msg_type = msg.get("msg_type")
    if msg_type != "tick":
        return

    tick = msg.get("tick") or {}
    # Legacy API: symbol/quote/epoch — new Options API may use underlying_* names
    symbol = tick.get("symbol") or tick.get("underlying_symbol")
    quote = tick.get("quote", tick.get("price"))
    epoch = tick.get("epoch", tick.get("epoch_ms"))
    if symbol is None or quote is None or epoch is None:
        return
    # Hard scope guard: only Volatility Index ticks may be persisted, even if
    # Deriv keeps streaming a stale subscription for a delisted symbol.
    if _eligible_symbols and symbol not in _eligible_symbols:
        return
    # Deriv 'epoch' is seconds; 'epoch_ms'? Use epoch*1000 as ms
    epoch_ms = int(epoch) * 1000 if int(epoch) < 10**12 else int(epoch)

    now = datetime.now(timezone.utc)
    doc = {
        "symbol": symbol,
        "displayName": _symbol_names.get(symbol, symbol),
        "price": float(quote),
        "epoch": int(epoch),
        "epochMs": epoch_ms,
        "localReceivedAt": now,
        "source": "deriv",
        "tickId": _tick_id(symbol, int(epoch), epoch_ms, float(quote)),
        "sequence": msg.get("req_id"),
        "createdAt": now,
        # processing status for the delay engine
        "delayed": False,
    }
    try:
        await col("market_ticks").insert_one(doc)
        set_status(
            "collector",
            lastTickAt=now.isoformat(),
            lastTickSymbol=symbol,
            lastTickPrice=float(quote),
        )
    except DuplicateKeyError:
        pass  # duplicate tick — ignore


async def _subscribe_all(client: DerivClient) -> None:
    symbols = await get_eligible_symbols()
    if not symbols:
        log.warning("No eligible instruments — skipping subscriptions")
        return

    eligible = set(symbols)
    # Drop subscriptions for symbols that are no longer eligible
    for sym in list(_active_subscriptions):
        if sym not in eligible:
            req_id = _active_subscriptions.pop(sym)
            try:
                await client.request({"forget": req_id})
                log.info("Unsubscribed stale symbol %s", sym)
            except Exception as exc:  # noqa: BLE001
                log.debug("Forget %s failed (subscription dies on disconnect anyway): %s", sym, exc)

    # Subscribe only symbols not already active — refreshes must not duplicate subs
    for sym in symbols:
        if sym in _active_subscriptions:
            continue
        try:
            resp = await client.subscribe({"ticks": sym, "subscribe": 1})
            _active_subscriptions[sym] = resp.get("req_id", 1)
        except Exception as exc:  # noqa: BLE001
            log.warning("Failed to subscribe %s: %s", sym, exc)
    log.info("Subscribed to %d instruments", len(_active_subscriptions))
    set_status("collector", subscribedCount=len(_active_subscriptions))


async def collector_loop(client: DerivClient) -> None:
    """Main collector coroutine: refresh instruments periodically and keep
    subscriptions alive across reconnects."""
    client.on_message(_on_deriv_message)
    last_refresh = 0.0
    while True:
        if client.is_connected:
            now = time.time()
            if now - last_refresh > config.instrument_refresh_sec:
                try:
                    await refresh_instruments(client)
                    await refresh_symbol_names()
                    await _subscribe_all(client)
                    last_refresh = now
                except Exception as exc:  # noqa: BLE001
                    log.exception("Instrument refresh failed: %s", exc)
            else:
                # Ensure subscriptions exist after reconnect
                if not _active_subscriptions:
                    await refresh_symbol_names()
                    await _subscribe_all(client)
        else:
            # WS dropped — Deriv subscriptions died with it; force resubscribe
            _active_subscriptions.clear()
        await asyncio.sleep(config.collector_poll_sec)


async def stop_collector() -> None:
    _active_subscriptions.clear()
