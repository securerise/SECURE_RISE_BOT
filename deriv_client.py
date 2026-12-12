"""Deriv public WebSocket client.

Connection management, auto-reconnect with exponential backoff, heartbeat,
request/response correlation and subscription tracking.

Only PUBLIC Deriv APIs are used (active_symbols, ticks). No authorize/buy.
"""
from __future__ import annotations

import asyncio
import itertools
import json
from typing import Any, Awaitable, Callable

import websockets
from websockets.exceptions import ConnectionClosed

from config import DERIV_WS_ENDPOINTS
from logging_config import get_logger

log = get_logger("deriv")

MsgHandler = Callable[[dict[str, Any]], Awaitable[None] | None]


class DerivClient:
    def __init__(self) -> None:
        self._ws = None
        self._req_ids = itertools.count(1)
        self._pending: dict[int, asyncio.Future] = {}
        self._subscriptions: dict[str, int] = {}  # subscription id -> req id
        self._handlers: list[MsgHandler] = []
        self._running = False
        self._connected = asyncio.Event()
        self._backoff = 1.0
        self.last_error: str | None = None
        self.connected_since: float | None = None
        self._endpoint_idx = 0
        self.active_endpoint: str | None = None

    # ── public API ──────────────────────────────────────────────
    def on_message(self, handler: MsgHandler) -> None:
        self._handlers.append(handler)

    @property
    def is_connected(self) -> bool:
        return self._connected.is_set() and self._ws is not None

    async def request(self, payload: dict[str, Any], timeout: float = 15.0) -> dict[str, Any]:
        """Send a request and await the correlated response."""
        if not self.is_connected:
            raise ConnectionError("Deriv websocket is not connected")
        req_id = next(self._req_ids)
        fut: asyncio.Future = asyncio.get_running_loop().create_future()
        self._pending[req_id] = fut
        msg = {**payload, "req_id": req_id}
        await self._ws.send(json.dumps(msg))
        try:
            resp = await asyncio.wait_for(fut, timeout=timeout)
        finally:
            self._pending.pop(req_id, None)
        if resp.get("error"):
            raise RuntimeError(f"Deriv API error: {resp['error']}")
        return resp

    async def subscribe(self, payload: dict[str, Any]) -> dict[str, Any]:
        """Send subscribe:1 request; returns the subscription response."""
        return await self.request({**payload, "subscribe": 1})

    # ── lifecycle ───────────────────────────────────────────────
    async def run(self) -> None:
        """Connect loop with exponential backoff. Runs until cancelled."""
        self._running = True
        while self._running:
            try:
                await self._connect_once()
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001
                self.last_error = str(exc)
                log.warning("Deriv connection failed: %s (retry in %.1fs)", exc, self._backoff)
                await asyncio.sleep(self._backoff)
                self._backoff = min(self._backoff * 2, 60.0)

    async def _connect_once(self) -> None:
        # Try endpoints in order; advance on each failure so a blocked host
        # (e.g. HTTP 520) doesn't stall reconnects.
        idx = self._endpoint_idx % len(DERIV_WS_ENDPOINTS)
        endpoint = DERIV_WS_ENDPOINTS[idx]
        self._endpoint_idx = idx + 1
        self.active_endpoint = endpoint
        log.info("Connecting to Deriv: %s", endpoint.split("?")[0])
        async with websockets.connect(
            endpoint,
            ping_interval=20,
            ping_timeout=20,
            close_timeout=5,
            max_size=10 * 1024 * 1024,
        ) as ws:
            self._ws = ws
            self._connected.set()
            self._endpoint_idx = idx  # prefer this endpoint on reconnect
            self._backoff = 1.0
            self.last_error = None
            import time

            self.connected_since = time.time()
            log.info("Deriv websocket connected")
            try:
                async for raw in ws:
                    await self._dispatch(raw)
            finally:
                self._connected.clear()
                self._ws = None
                for fut in self._pending.values():
                    if not fut.done():
                        fut.set_exception(ConnectionError("Deriv disconnected"))
                self._pending.clear()

    async def _dispatch(self, raw: str) -> None:
        try:
            msg = json.loads(raw)
        except json.JSONDecodeError:
            log.warning("Non-JSON message from Deriv: %r", raw[:200])
            return

        req_id = msg.get("req_id")
        if req_id is not None and req_id in self._pending:
            self._pending[req_id].set_result(msg)
            return

        # Subscription tick / other async messages have no pending future
        for handler in self._handlers:
            try:
                result = handler(msg)
                if asyncio.iscoroutine(result):
                    await result
            except Exception:  # noqa: BLE001
                log.exception("Message handler failed")

    async def close(self) -> None:
        self._running = False
        if self._ws is not None:
            try:
                await self._ws.close()
            except Exception:  # noqa: BLE001
                pass
            self._ws = None
            self._connected.clear()
