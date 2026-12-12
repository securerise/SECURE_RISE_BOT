"""Candle aggregation engine.

Builds OHLC candles from DELAYED ticks only (never the live feed, to avoid
look-ahead bias). Upserts the currently-forming candle and finalizes candles
when their timeframe closes.
"""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone

from database import col
from logging_config import get_logger
from status import set_status

log = get_logger("candles")

TIMEFRAMES_SEC = [60, 300, 900]  # 1m, 5m, 15m


def _bucket_start(epoch_ms: int, timeframe_sec: int) -> int:
    bucket_ms = timeframe_sec * 1000
    return (epoch_ms // bucket_ms) * bucket_ms


async def _process_tick_for_candles(tick: dict) -> None:
    symbol = tick["symbol"]
    price = float(tick["price"])
    epoch_ms = int(tick.get("sourceEpochMs") or tick.get("epochMs") or 0)
    ts = datetime.fromtimestamp(epoch_ms / 1000, tz=timezone.utc)

    for tf in TIMEFRAMES_SEC:
        open_ms = _bucket_start(epoch_ms, tf)
        open_time = datetime.fromtimestamp(open_ms / 1000, tz=timezone.utc)
        close_time = datetime.fromtimestamp(open_ms / 1000 + tf, tz=timezone.utc)

        coll = col("market_candles")
        existing = await coll.find_one(
            {"symbol": symbol, "timeframeSec": tf, "openTime": open_time}
        )
        if existing is None:
            await coll.update_one(
                {"symbol": symbol, "timeframeSec": tf, "openTime": open_time},
                {
                    "$setOnInsert": {
                        "symbol": symbol,
                        "timeframeSec": tf,
                        "openTime": open_time,
                        "closeTime": close_time,
                        "open": price,
                        "source": "deriv_delayed",
                        "finalized": False,
                        "createdAt": datetime.now(timezone.utc),
                    },
                    "$inc": {"tickCount": 1},
                    "$max": {"high": price},
                    "$min": {"low": price},
                    "$set": {"close": price, "updatedAt": datetime.now(timezone.utc)},
                },
                upsert=True,
            )
        else:
            await coll.update_one(
                {"symbol": symbol, "timeframeSec": tf, "openTime": open_time},
                {
                    "$inc": {"tickCount": 1},
                    "$max": {"high": price},
                    "$min": {"low": price},
                    "$set": {"close": price, "updatedAt": datetime.now(timezone.utc)},
                },
            )


async def candle_engine_loop() -> None:
    """Poll recently-published delayed ticks and fold them into candles."""
    coll = col("delayed_market_ticks")
    last_seen_id = None
    while True:
        try:
            query = {"publishedAt": {"$exists": True}, "candleProcessed": {"$ne": True}}
            ticks = await coll.find(query).sort("sourceEpochMs", 1).limit(500).to_list(length=500)
            for tick in ticks:
                await _process_tick_for_candles(tick)
                await coll.update_one(
                    {"_id": tick["_id"]}, {"$set": {"candleProcessed": True}}
                )
            if ticks:
                set_status("candle_engine", lastBatch=len(ticks))
        except Exception as exc:  # noqa: BLE001
            log.exception("Candle engine error: %s", exc)
            await asyncio.sleep(2)
            continue
        await asyncio.sleep(1.0)
