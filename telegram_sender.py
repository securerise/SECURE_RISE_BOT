"""Telegram Bot API sender for Secure Rise reports.

Uses only the Python standard library so the worker does not need an HTTP
dependency. The bot token is read from config and is never logged.
"""
from __future__ import annotations

import json
import socket
import urllib.error
import urllib.request
import uuid
from typing import Any, Optional


class TelegramError(Exception):
    pass


class TelegramAPIError(TelegramError):
    def __init__(self, message: str, *, error_code: Optional[int] = None, retry_after: Optional[float] = None):
        super().__init__(message)
        self.error_code = error_code
        self.retry_after = retry_after


class TelegramRateLimitError(TelegramAPIError):
    pass


class TelegramUncertainError(TelegramError):
    """The request may have reached Telegram but the response was lost."""


def _multipart_body(fields: dict[str, str], file_field: str, filename: str, data: bytes, boundary: str, content_type: str = "image/png") -> bytes:
    chunks: list[bytes] = []
    for name, value in fields.items():
        chunks.append(f"--{boundary}\r\n".encode())
        chunks.append(f'Content-Disposition: form-data; name="{name}"\r\n\r\n'.encode())
        chunks.append(str(value).encode("utf-8"))
        chunks.append(b"\r\n")
    chunks.append(f"--{boundary}\r\n".encode())
    chunks.append(
        f'Content-Disposition: form-data; name="{file_field}"; filename="{filename}"\r\n'
        f"Content-Type: {content_type}\r\n\r\n".encode()
    )
    chunks.append(data)
    chunks.append(b"\r\n")
    chunks.append(f"--{boundary}--\r\n".encode())
    return b"".join(chunks)


def _parse_error_body(body: bytes) -> dict[str, Any]:
    try:
        parsed = json.loads(body.decode("utf-8", errors="replace"))
        if isinstance(parsed, dict):
            return parsed
    except Exception:
        pass
    return {"description": body.decode("utf-8", errors="replace")[:500]}


def send_photo(
    chat_id: str,
    image_bytes: bytes,
    caption: str,
    *,
    bot_token: Optional[str] = None,
    timeout: float = 30.0,
) -> dict[str, Any]:
    """Send a PNG photo to Telegram. Returns the API `result` object."""
    return send_photo_file(
        chat_id,
        image_bytes,
        caption,
        filename="secure-rise-report.png",
        content_type="image/png",
        bot_token=bot_token,
        timeout=timeout,
    )


def send_photo_file(
    chat_id: str,
    image_bytes: bytes,
    caption: str,
    *,
    filename: str = "image.jpg",
    content_type: str = "image/jpeg",
    bot_token: Optional[str] = None,
    timeout: float = 30.0,
) -> dict[str, Any]:
    """Send an arbitrary image file (JPEG/PNG) to Telegram as a photo."""
    if bot_token is None:
        from config import config

        bot_token = config.telegram_bot_token
    chat = str(chat_id or "").strip()
    if not bot_token:
        raise TelegramAPIError("Telegram bot token is not configured")
    if not chat:
        raise TelegramAPIError("Telegram chat/channel id is not configured")
    if not image_bytes:
        raise TelegramAPIError("Cannot send an empty image")

    boundary = f"----secureRiseReport{uuid.uuid4().hex}"
    body = _multipart_body(
        {"chat_id": chat, "caption": caption or ""},
        "photo",
        filename,
        image_bytes,
        boundary,
        content_type=content_type,
    )
    url = f"https://api.telegram.org/bot{bot_token}/sendPhoto"
    request = urllib.request.Request(
        url,
        data=body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
    except urllib.error.HTTPError as exc:
        raw = exc.read() if hasattr(exc, "read") else b""
        payload = _parse_error_body(raw)
        description = str(payload.get("description") or payload.get("message") or f"HTTP {exc.code}")
        parameters = payload.get("parameters") if isinstance(payload.get("parameters"), dict) else {}
        retry_after = parameters.get("retry_after")
        if exc.code == 429 or payload.get("error_code") == 429:
            raise TelegramRateLimitError(description, error_code=429, retry_after=float(retry_after) if retry_after is not None else None)
        raise TelegramAPIError(description, error_code=payload.get("error_code") or exc.code)
    except (TimeoutError, socket.timeout) as exc:
        raise TelegramUncertainError(f"Telegram request timed out: {exc}")
    except urllib.error.URLError as exc:
        reason = getattr(exc, "reason", exc)
        if isinstance(reason, (TimeoutError, socket.timeout)) or "timed out" in str(reason).lower():
            raise TelegramUncertainError(f"Telegram request timed out: {reason}")
        raise TelegramAPIError(f"Telegram network error: {reason}")

    payload = _parse_error_body(raw)
    if not payload.get("ok"):
        description = str(payload.get("description") or "Telegram API returned ok=false")
        parameters = payload.get("parameters") if isinstance(payload.get("parameters"), dict) else {}
        retry_after = parameters.get("retry_after")
        if payload.get("error_code") == 429:
            raise TelegramRateLimitError(description, error_code=429, retry_after=float(retry_after) if retry_after is not None else None)
        raise TelegramAPIError(description, error_code=payload.get("error_code"))
    result = payload.get("result")
    return result if isinstance(result, dict) else {}


def _post_json(url: str, payload: dict[str, Any], *, timeout: float) -> dict[str, Any]:
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            raw = response.read()
    except urllib.error.HTTPError as exc:
        raw = exc.read() if hasattr(exc, "read") else b""
        parsed = _parse_error_body(raw)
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

    parsed = _parse_error_body(raw)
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
    result = parsed.get("result")
    return result if isinstance(result, dict) else {}


def send_message(
    chat_id: str,
    text: str,
    *,
    bot_token: Optional[str] = None,
    timeout: float = 30.0,
    parse_mode: Optional[str] = None,
) -> dict[str, Any]:
    """Send a plain text message to Telegram. Returns the API `result` object."""
    if bot_token is None:
        from config import config

        bot_token = config.telegram_bot_token
    chat = str(chat_id or "").strip()
    if not bot_token:
        raise TelegramAPIError("Telegram bot token is not configured")
    if not chat:
        raise TelegramAPIError("Telegram chat/channel id is not configured")
    body_text = (text or "").strip()
    if not body_text:
        raise TelegramAPIError("Cannot send an empty message")

    payload: dict[str, Any] = {"chat_id": chat, "text": body_text[:4096]}
    if parse_mode:
        payload["parse_mode"] = parse_mode
    url = f"https://api.telegram.org/bot{bot_token}/sendMessage"
    return _post_json(url, payload, timeout=timeout)
