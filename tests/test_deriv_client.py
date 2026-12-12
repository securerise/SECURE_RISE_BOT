"""DerivClient message dispatch tests — no real websocket needed."""
import asyncio
import json

import pytest

from deriv_client import DerivClient


class FakeWS:
    def __init__(self):
        self.sent = []

    async def send(self, msg):
        self.sent.append(msg)


def _connected_client():
    client = DerivClient()
    client._ws = FakeWS()
    client._connected.set()
    return client


@pytest.mark.asyncio
async def test_request_response_correlation():
    client = _connected_client()

    async def responder():
        await asyncio.sleep(0.05)
        await client._dispatch(json.dumps({"req_id": 1, "active_symbols": []}))

    task = asyncio.create_task(responder())
    resp = await client.request({"active_symbols": "brief"}, timeout=2)
    await task
    assert resp == {"req_id": 1, "active_symbols": []}
    assert client._ws.sent and json.loads(client._ws.sent[0])["req_id"] == 1


@pytest.mark.asyncio
async def test_subscription_tick_dispatches_to_handlers():
    client = DerivClient()
    received = []

    def handler(msg):
        received.append(msg)

    client.on_message(handler)
    await client._dispatch(json.dumps({"msg_type": "tick", "tick": {"symbol": "R_10", "quote": 1.5, "epoch": 1700000000}}))
    assert received and received[0]["msg_type"] == "tick"


@pytest.mark.asyncio
async def test_error_response_raises():
    client = _connected_client()

    async def responder():
        await asyncio.sleep(0.05)
        await client._dispatch(json.dumps({"req_id": 1, "error": {"code": "InputValidationFailed"}}))

    task = asyncio.create_task(responder())
    with pytest.raises(RuntimeError, match="Deriv API error"):
        await client.request({"ticks": "BAD"}, timeout=2)
    await task
