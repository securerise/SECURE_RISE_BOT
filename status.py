"""Writes market_status heartbeat documents for worker health."""
from __future__ import annotations

import asyncio
import socket
import time
from datetime import datetime, timezone

from config import config
from database import col
from logging_config import get_logger

log = get_logger("status")


def worker_id() -> str:
    return f"{socket.gethostname()}:{int(time.time())}"


WORKER_ID = worker_id()


def set_status(component: str, **fields) -> None:
    """Upsert a market_status doc keyed by component."""
    try:
        col("market_status").update_one(
            {"key": component},
            {
                "$set": {
                    **fields,
                    "workerId": WORKER_ID,
                    "updatedAt": datetime.now(timezone.utc),
                },
                "$setOnInsert": {"key": component, "createdAt": datetime.now(timezone.utc)},
            },
            upsert=True,
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("Failed to write status for %s: %s", component, exc)


async def status_heartbeat(connected_fn=None) -> None:
    """Periodic worker heartbeat. connected_fn() -> bool for Deriv state."""
    import os

    while True:
        set_status(
            "worker",
            alive=True,
            pid=os.getpid(),
            workerId=WORKER_ID,
            derivConnected=connected_fn() if connected_fn else None,
        )
        await asyncio.sleep(config.heartbeat_interval)
