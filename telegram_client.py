"""Small async Telegram Bot API client for the interactive bot.

Uses only the standard library + asyncio.to_thread so the worker does not
need another HTTP dependency. Reuses the existing report sender exceptions.
"""
from __future__ import annotations

import asyncio
import json
import socket
import urllib.error
import urllib.request
from typing import Any, Optional

from telegram_sender import (
    TelegramAPIError,
    TelegramRateLimitError,
    TelegramUncertainError,
    send_photo_file,
)

API_BASE = "https://api.telegram.org"


def _bot_token() -> str:
    from config import config

    token = (config.telegram_bot_token or "").strip()
    if not token:
        raise TelegramAPIError("Telegram bot token is not configured")
    return token


def _parse_payload(raw: bytes) -> dict[str, Any]:
    try:
        parsed = json.loads(raw.decode("utf-8", errors="replace"))
        if isinstance(parsed, dict):
            return parsed
    except Exception:
        pass
    return {"description": raw.decode("utf-8", errors="replace")[:500]}


def _api_call(method: str, payload: Optional[dict[str, Any]] = None, timeout: float = 30.0) -> Any:
    token = _bot_token()
    url = f"{API_BASE}/bot{token}/{method}"
    body = json.dumps(payload or {}).encode("utf-8")
    request = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
    except urllib.error.HTTPError as exc:
        raw = exc.read() if hasattr(exc, "read") else b""
        parsed = _parse_payload(raw)
        description = str(parsed.get("description") or parsed.get("message") or f"HTTP {exc.code}")
        parameters = parsed.get("parameters") if isinstance(parsed.get("parameters"), dict) else {}
        retry_after = parameters.get("retry_after")
        if exc.code == 429 or parsed.get("error_code") == 429:
            raise TelegramRateLimitError(
                description,
                error_code=429,
                retry_after=float(retry_after) if retry_after is not None else None,
            )
        raise TelegramAPIError(description, error_code=parsed.get("error_code") or exc.code)
    except (TimeoutError, socket.timeout) as exc:
        raise TelegramUncertainError(f"Telegram request timed out: {exc}")
    except urllib.error.URLError as exc:
        reason = getattr(exc, "reason", exc)
        if isinstance(reason, (TimeoutError, socket.timeout)) or "timed out" in str(reason).lower():
            raise TelegramUncertainError(f"Telegram request timed out: {reason}")
        raise TelegramAPIError(f"Telegram network error: {reason}")

    parsed = _parse_payload(raw)
    if not parsed.get("ok"):
        description = str(parsed.get("description") or "Telegram API returned ok=false")
        parameters = parsed.get("parameters") if isinstance(parsed.get("parameters"), dict) else {}
        retry_after = parameters.get("retry_after")
        if parsed.get("error_code") == 429:
            raise TelegramRateLimitError(
                description,
                error_code=429,
                retry_after=float(retry_after) if retry_after is not None else None,
            )
        raise TelegramAPIError(description, error_code=parsed.get("error_code"))
    return parsed.get("result")


async def call(method: str, payload: Optional[dict[str, Any]] = None, timeout: float = 30.0) -> Any:
    return await asyncio.to_thread(_api_call, method, payload, timeout)


async def get_updates(offset: Optional[int] = None, timeout: float = 25.0) -> list[dict[str, Any]]:
    payload: dict[str, Any] = {
        "timeout": int(timeout),
        "allowed_updates": ["message", "callback_query"],
    }
    if offset:
        payload["offset"] = int(offset)
    result = await call("getUpdates", payload, timeout=timeout + 10)
    return result if isinstance(result, list) else []


async def get_chat_member(chat_id: Any, user_id: Any, *, timeout: float = 15.0) -> dict[str, Any]:
    result = await call("getChatMember", {"chat_id": chat_id, "user_id": int(user_id)}, timeout=timeout)
    return result if isinstance(result, dict) else {}


async def send_message(
    chat_id: Any,
    text: str,
    *,
    reply_markup: Optional[dict[str, Any]] = None,
    parse_mode: Optional[str] = None,
    timeout: float = 30.0,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "chat_id": chat_id,
        "text": (text or "")[:4096],
        "disable_web_page_preview": True,
    }
    if parse_mode:
        payload["parse_mode"] = parse_mode
    if reply_markup:
        payload["reply_markup"] = reply_markup
    result = await call("sendMessage", payload, timeout=timeout)
    return result if isinstance(result, dict) else {}


async def answer_callback_query(
    callback_query_id: str,
    *,
    text: Optional[str] = None,
    show_alert: bool = False,
    timeout: float = 15.0,
) -> None:
    payload: dict[str, Any] = {"callback_query_id": callback_query_id}
    if text:
        payload["text"] = text[:200]
    if show_alert:
        payload["show_alert"] = True
    await call("answerCallbackQuery", payload, timeout=timeout)


async def edit_message_text(
    chat_id: Any,
    message_id: Any,
    text: str,
    *,
    reply_markup: Optional[dict[str, Any]] = None,
    parse_mode: Optional[str] = None,
    timeout: float = 15.0,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "chat_id": chat_id,
        "message_id": int(message_id),
        "text": (text or "")[:4096],
        "disable_web_page_preview": True,
    }
    if parse_mode:
        payload["parse_mode"] = parse_mode
    if reply_markup:
        payload["reply_markup"] = reply_markup
    result = await call("editMessageText", payload, timeout=timeout)
    return result if isinstance(result, dict) else {}


async def delete_message(chat_id: Any, message_id: Any, *, timeout: float = 15.0) -> bool:
    try:
        await call("deleteMessage", {"chat_id": chat_id, "message_id": int(message_id)}, timeout=timeout)
        return True
    except Exception:  # noqa: BLE001
        return False


async def send_photo(
    chat_id: Any,
    image_bytes: bytes,
    caption: str,
    *,
    filename: str = "secure-rise-report.png",
    content_type: str = "image/png",
    timeout: float = 45.0,
) -> dict[str, Any]:
    return await asyncio.to_thread(
        send_photo_file,
        chat_id,
        image_bytes,
        caption,
        filename=filename,
        content_type=content_type,
        timeout=timeout,
    )
