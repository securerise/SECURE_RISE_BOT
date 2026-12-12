"""Delayed market feed engine.

Every live tick gets a delayed_market_ticks document scheduled at
publishAt = sourceEpoch + DELAY_SECONDS. A publisher loop flips publishedAt
once the time arrives, preserving source ordering. Pending docs survive
restarts — the loop simply picks them up again.
"""
from __future__ import annotations

import asyncio
import time
from datetime import datetime, timezone

from database import col
from logging_config import get_logger
from status import set_status

log = get_logger("delay_engine")


async def schedule_tick(tick_doc: dict) -> None:
    """Create the delayed counterpart for a freshly stored live tick."""
    publish_ms = int(tick_doc["epochMs"]) + config_delay_ms()
    await col("delayed_market_ticks").update_one(
        {"sourceTickId": tick_doc["tickId"]},
        {
            "$setOnInsert": {
                "symbol": tick_doc["symbol"],
                "displayName": tick_doc.get("displayName"),
                "sourceTickId": tick_doc["tickId"],
                "sourceEpoch": tick_doc["epoch"],
                "sourceEpochMs": tick_doc["epochMs"],
                "sourcePrice": tick_doc["price"],
                "publishAt": datetime.fromtimestamp(publish_ms / 1000, tz=timezone.utc),
                "price": tick_doc["price"],
                "createdAt": datetime.now(timezone.utc),
            }
        },
        upsert=True,
    )
    await col("market_ticks").update_one(
        {"tickId": tick_doc["tickId"]}, {"$set": {"delayed": True}}
    )


def config_delay_ms() -> int:
    from config import config

    return config.delay_seconds * 1000


async def delay_engine_loop() -> None:
    """Schedule new live ticks into the delayed feed, then publish due ones
    in source order. Also recovers ticks missed before a restart."""
    coll = col("delayed_market_ticks")
    live = col("market_ticks")
    while True:
        try:
            # 1) Schedule any live ticks not yet delayed (also restart recovery)
            unscheduled = await live.find(
                {"delayed": {"$ne": True}},
                {"symbol": 1, "displayName": 1, "price": 1, "epoch": 1, "epochMs": 1, "tickId": 1},
            ).sort("epochMs", 1).limit(500).to_list(length=500)
            for tick in unscheduled:
                await schedule_tick(tick)

            # 2) Publish due delayed ticks
            now = datetime.now(timezone.utc)
            # Fetch a batch of due, unpublished ticks ordered by source time
            due = await coll.find(
                {"publishedAt": {"$exists": False}, "publishAt": {"$lte": now}},
                {"_id": 1, "symbol": 1, "sourceEpochMs": 1, "price": 1, "sourceTickId": 1},
            ).sort("sourceEpochMs", 1).limit(500).to_list(length=500)
            for doc in due:
                res = await coll.update_one(
                    {"_id": doc["_id"], "publishedAt": {"$exists": False}},
                    {"$set": {"publishedAt": now}},
                )
                if res.modified_count:
                    set_status(
                        "delay_engine",
                        lastPublishedAt=now.isoformat(),
                        lastPublishedSymbol=doc.get("symbol"),
                        lastPublishedPrice=doc.get("price"),
                    )
            pending = await coll.count_documents({"publishedAt": {"$exists": False}})
            set_status("delay_engine", pendingCount=pending)
        except Exception as exc:  # noqa: BLE001
            log.exception("Delay engine error: %s", exc)
            await asyncio.sleep(2)
            continue
        await asyncio.sleep(0.5)
