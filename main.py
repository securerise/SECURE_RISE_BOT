"""SECURE-RISE trading bot worker entrypoint.

Runs: Deriv WS connection, instrument discovery, tick collector,
delay engine, candle engine, status heartbeat and the demo bot engine.
"""
from __future__ import annotations

import asyncio
import signal

from config import config
from database import ensure_indexes, ping
from deriv_client import DerivClient
from instruments import refresh_instruments
from logging_config import get_logger, setup_logging
from market_collector import collector_loop
from candle_engine import candle_engine_loop
from delay_engine import delay_engine_loop
from status import set_status, status_heartbeat
from bot_engine import bot_engine_loop
from report_engine import report_worker_loop
from message_scheduler import scheduler_worker_loop
from auto_bot_engine import auto_bot_engine_loop
from telegram_interactive import interactive_bot_loop
from tg_trade_progress import trade_progress_loop
from user_report_delivery import user_report_delivery_loop

log = get_logger("main")


async def main() -> None:
    setup_logging()
    log.info("SECURE-RISE bot worker starting (env=%s)", config.bot_env)

    await ping()
    await ensure_indexes()

    client = DerivClient()
    tasks = [
        asyncio.create_task(client.run(), name="deriv"),
        asyncio.create_task(collector_loop(client), name="collector"),
        asyncio.create_task(delay_engine_loop(), name="delay_engine"),
        asyncio.create_task(candle_engine_loop(), name="candle_engine"),
        asyncio.create_task(status_heartbeat(lambda: client.is_connected), name="heartbeat"),
        asyncio.create_task(bot_engine_loop(), name="bot_engine"),
        asyncio.create_task(report_worker_loop(), name="report_worker"),
        asyncio.create_task(scheduler_worker_loop(), name="tg_scheduler"),
        asyncio.create_task(auto_bot_engine_loop(), name="auto_bot"),
    ]
    if config.tg_interactive_enabled:
        tasks.append(asyncio.create_task(interactive_bot_loop(), name="tg_interactive"))
    tasks.append(asyncio.create_task(user_report_delivery_loop(), name="user_report_delivery"))
    tasks.append(asyncio.create_task(trade_progress_loop(), name="tg_trade_progress"))

    # Initial instrument discovery once connected
    async def bootstrap_instruments():
        while not client.is_connected:
            await asyncio.sleep(1)
        try:
            await refresh_instruments(client)
        except Exception as exc:  # noqa: BLE001
            log.warning("Initial instrument refresh failed: %s", exc)

    tasks.append(asyncio.create_task(bootstrap_instruments(), name="bootstrap"))

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:
            pass  # Windows

    await stop.wait()
    log.info("Shutdown signal received — closing")
    await client.close()
    for t in tasks:
        t.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    set_status("worker", alive=False)
    log.info("Worker stopped")


if __name__ == "__main__":
    asyncio.run(main())
