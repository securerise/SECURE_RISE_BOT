"""Scheduled Telegram channel message worker.

Reads message configuration from MongoDB (`tg_message_types`), decides what is
due, renders the text and publishes it to the Telegram channel through
`telegram_sender`. Also drains the manual send queue (`tg_message_queue`) used
by the admin "Live Demo" button, and emits bot lifecycle events for message
types that have `autoEvents` enabled.

This module is completely separate from the trading/report pipeline: it only
reads configuration collections and writes its own log/queue documents. It
never generates images — banner images are the static files served from
`/BANNER_IMG/` on the website.
"""
from __future__ import annotations

import asyncio
import random
import re
import urllib.request
from datetime import datetime, time as dtime, timedelta, timezone
from typing import Any, Optional
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pymongo import ReturnDocument

from config import config
from database import col
from logging_config import get_logger
from telegram_sender import (
    TelegramAPIError,
    TelegramRateLimitError,
    TelegramUncertainError,
    send_message,
    send_photo_file,
)

log = get_logger("message_scheduler")

TYPES_COLLECTION = "tg_message_types"
QUEUE_COLLECTION = "tg_message_queue"
LOG_COLLECTION = "tg_message_log"
SETTINGS_COLLECTION = "tg_scheduler_settings"
SETTINGS_KEY = "global"

BANNER_FILES = tuple(f"banner{i}.jfif" for i in range(1, 9))
CAPTION_LIMIT = 1024
MAX_TEXT = 4096

_PLACEHOLDER_RE = re.compile(r"\{\{\s*([a-zA-Z_]+)\s*\}\}")

# In-memory banner cache: filename -> (fetched_at_monotonic, bytes)
_banner_cache: dict[str, tuple[float, bytes]] = {}
BANNER_CACHE_TTL = 3600.0


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _as_utc(value: Any) -> Optional[datetime]:
    """Motor returns naive UTC datetimes; normalise to aware for comparisons."""
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


def _types():
    return col(TYPES_COLLECTION)


def _queue():
    return col(QUEUE_COLLECTION)


def _log_col():
    return col(LOG_COLLECTION)


def _settings_col():
    return col(SETTINGS_COLLECTION)


def _tz(name: Optional[str]) -> ZoneInfo:
    try:
        return ZoneInfo((name or "").strip() or "UTC")
    except (ZoneInfoNotFoundError, ValueError, Exception):  # noqa: BLE001
        try:
            return ZoneInfo("UTC")
        except Exception:  # noqa: BLE001
            return timezone.utc  # type: ignore[return-value]


async def _load_settings() -> dict:
    doc = await _settings_col().find_one({"key": SETTINGS_KEY})
    return doc if isinstance(doc, dict) else {"key": SETTINGS_KEY, "enabled": True}


async def _save_settings(fields: dict) -> None:
    await _settings_col().update_one(
        {"key": SETTINGS_KEY},
        {
            "$set": {**fields, "updatedAt": _now()},
            "$setOnInsert": {
                "key": SETTINGS_KEY,
                "createdAt": _now(),
                "enabled": True,
                "timezone": "Africa/Lagos",
                "bannersBaseUrl": "",
            },
        },
        upsert=True,
    )


# ---------------------------------------------------------------------------
# Trade statistics for dynamic (analytics) messages
# ---------------------------------------------------------------------------
async def _trade_stats(since: datetime, until: datetime) -> dict[str, Any]:
    pipeline = [
        {
            "$match": {
                "status": "settled",
                "$or": [
                    {"settledAt": {"$gte": since, "$lt": until}},
                    {"settledAt": {"$exists": False}, "createdAt": {"$gte": since, "$lt": until}},
                ],
            }
        },
        {
            "$group": {
                "_id": None,
                "total": {"$sum": 1},
                "wins": {"$sum": {"$cond": [{"$eq": ["$outcome", "won"]}, 1, 0]}},
                "losses": {"$sum": {"$cond": [{"$eq": ["$outcome", "lost"]}, 1, 0]}},
                "grossProfit": {"$sum": {"$cond": [{"$gt": ["$profitLoss", 0]}, "$profitLoss", 0]}},
                "grossLoss": {"$sum": {"$cond": [{"$lt": ["$profitLoss", 0]}, {"$abs": "$profitLoss"}, 0]}},
                "net": {"$sum": {"$ifNull": ["$profitLoss", 0]}},
                "instruments": {"$addToSet": "$instrument"},
                "demo": {"$sum": {"$cond": [{"$eq": ["$accountType", "demo"]}, 1, 0]}},
                "live": {"$sum": {"$cond": [{"$eq": ["$accountType", "live"]}, 1, 0]}},
            }
        },
    ]
    rows = await col("bot_transactions").aggregate(pipeline).to_list(length=1)
    row = rows[0] if rows else {}
    total = int(row.get("total") or 0)
    wins = int(row.get("wins") or 0)
    losses = int(row.get("losses") or 0)
    instruments = sorted({str(i) for i in (row.get("instruments") or []) if i})
    return {
        "totalTrades": total,
        "wins": wins,
        "losses": losses,
        "winRate": round((wins / total) * 100, 1) if total else 0,
        "grossProfit": float(row.get("grossProfit") or 0),
        "grossLoss": float(row.get("grossLoss") or 0),
        "netProfitLoss": float(row.get("net") or 0),
        "markets": ", ".join(instruments) if instruments else "—",
        "demoTrades": int(row.get("demo") or 0),
        "liveTrades": int(row.get("live") or 0),
    }


async def _stats_for_type(msg_type: dict, tz: ZoneInfo, now_utc: datetime) -> dict[str, Any]:
    dynamic = msg_type.get("dynamic") or "none"
    if dynamic == "none":
        return {}
    local_now = now_utc.astimezone(tz)
    if dynamic == "daily_trades":
        day_start_local = datetime.combine(local_now.date(), dtime.min, tzinfo=tz)
        day_end_local = day_start_local + timedelta(days=1)
        since = day_start_local.astimezone(timezone.utc)
        until = day_end_local.astimezone(timezone.utc)
        stats = await _trade_stats(since, until)
        stats["date"] = local_now.strftime("%A, %d %B %Y")
        return stats
    if dynamic == "weekly_trades":
        # Rolling 7-day window ending now.
        since = now_utc - timedelta(days=7)
        stats = await _trade_stats(since, now_utc)
        stats["date"] = f"Week ending {local_now.strftime('%A, %d %B %Y')}"
        return stats
    return {}


def _money(value: float) -> str:
    sign = "-" if value < 0 else ""
    return f"{sign}${abs(value):,.2f}"


def _render(body: str, context: dict[str, Any]) -> str:
    def repl(match: re.Match) -> str:
        key = match.group(1)
        value = context.get(key)
        if value is None:
            return match.group(0)
        if key in {"grossProfit", "grossLoss", "netProfitLoss"}:
            return _money(float(value))
        if key == "winRate":
            return f"{float(value):.1f}"
        return str(value)

    return _PLACEHOLDER_RE.sub(repl, body or "")


# ---------------------------------------------------------------------------
# Scheduling decisions
# ---------------------------------------------------------------------------
def _schedule(msg_type: dict) -> dict:
    s = msg_type.get("schedule")
    return s if isinstance(s, dict) else {}


def _tz_for(msg_type: dict, settings: dict) -> ZoneInfo:
    return _tz(msg_type.get("timezone") or settings.get("timezone") or "UTC")


def _parse_hhmm(value: Any) -> Optional[dtime]:
    try:
        hh, mm = str(value or "").split(":")
        return dtime(int(hh), int(mm))
    except Exception:  # noqa: BLE001
        return None


def _next_daily_utc(local_today: Any, hhmm: dtime, tz: ZoneInfo, now_utc: datetime) -> Optional[datetime]:
    """Next occurrence of hh:mm in tz, as UTC datetime."""
    candidate = datetime.combine(local_today, hhmm, tzinfo=tz)
    if candidate.astimezone(timezone.utc) <= now_utc:
        candidate += timedelta(days=1)
    return candidate.astimezone(timezone.utc)


def _compute_next_send(msg_type: dict, tz: ZoneInfo, now_utc: datetime) -> Optional[datetime]:
    """Best-effort next scheduled send time (UTC) for display purposes."""
    s = _schedule(msg_type)
    kind = s.get("kind")
    local_now = now_utc.astimezone(tz)
    if kind == "daily":
        hhmm = _parse_hhmm(s.get("time")) or dtime(9, 0)
        return _next_daily_utc(local_now.date(), hhmm, tz, now_utc)
    if kind == "weekly":
        days = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
        target = str(s.get("day") or "sunday").lower()
        idx = days.index(target) if target in days else 6
        hhmm = _parse_hhmm(s.get("time")) or dtime(18, 0)
        for add in range(0, 14):
            day = local_now.date() + timedelta(days=add)
            if day.weekday() != idx:
                continue
            candidate = datetime.combine(day, hhmm, tzinfo=tz).astimezone(timezone.utc)
            if candidate > now_utc:
                return candidate
        return None
    if kind == "interval":
        hours = float(s.get("everyHours") or 12)
        jitter = float(s.get("jitterMinutes") or 0)
        spread = timedelta(minutes=random.uniform(-jitter, jitter)) if jitter > 0 else timedelta(0)
        last = _as_utc(msg_type.get("lastSentAt")) or now_utc
        nxt = last + timedelta(hours=hours) + spread
        return max(nxt, now_utc + timedelta(minutes=5))
    return None


def _is_due(msg_type: dict, settings: dict, now_utc: datetime) -> bool:
    if not msg_type.get("enabled", True):
        return False
    s = _schedule(msg_type)
    kind = s.get("kind")
    if kind == "manual":
        return False
    if settings.get("enabled") is False:
        return False
    tz = _tz_for(msg_type, settings)
    local_now = now_utc.astimezone(tz)

    if kind in ("daily", "weekly"):
        hhmm = _parse_hhmm(s.get("time"))
        if not hhmm:
            return False
        if kind == "weekly":
            days = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"]
            target = str(s.get("day") or "sunday").lower()
            if local_now.weekday() != (days.index(target) if target in days else 6):
                return False
        # Only fire inside a window after the scheduled time — never catch up
        # hours later (a "good morning" at 5pm looks like a bot).
        grace = float(s.get("graceMinutes") or 90)
        send_at = datetime.combine(local_now.date(), hhmm, tzinfo=tz)
        window_end = send_at + timedelta(minutes=grace)
        if local_now < send_at or local_now > window_end:
            return False
        last_local = msg_type.get("lastSentLocalDate")
        today_key = local_now.date().isoformat()
        return last_local != today_key

    if kind == "interval":
        # nextSendAt is initialised/persisted by process_scheduled before this
        # check runs, so a missing value simply means "not due yet".
        next_send = _as_utc(msg_type.get("nextSendAt"))
        return next_send is not None and next_send <= now_utc

    return False


# ---------------------------------------------------------------------------
# Variant selection
# ---------------------------------------------------------------------------
def _enabled_variants(msg_type: dict) -> list[dict]:
    variants = msg_type.get("variants")
    if not isinstance(variants, list):
        return []
    return [v for v in variants if isinstance(v, dict) and v.get("enabled", True) and v.get("body")]


def _pick_variant(msg_type: dict, event: Optional[str] = None) -> Optional[dict]:
    variants = _enabled_variants(msg_type)
    if not variants:
        return None
    if event:
        matched = [v for v in variants if (v.get("event") or "").lower() == event]
        if matched:
            variants = matched
    if msg_type.get("rotation") == "random":
        return random.choice(variants)
    idx = int(msg_type.get("rotationIndex") or 0) % len(variants)
    return variants[idx]


# ---------------------------------------------------------------------------
# Banner images
# ---------------------------------------------------------------------------
def _banner_base_url(settings: dict) -> str:
    return (
        str(settings.get("bannersBaseUrl") or "").strip()
        or config.tg_messages_base_url
    ).rstrip("/")


def _fetch_banner(filename: str, base_url: str) -> bytes:
    import time

    now_mono = time.monotonic()
    cached = _banner_cache.get(filename)
    if cached and now_mono - cached[0] < BANNER_CACHE_TTL:
        return cached[1]
    url = f"{base_url}/BANNER_IMG/{filename}"
    req = urllib.request.Request(url, headers={"User-Agent": "SecureRiseBot/1.0"})
    with urllib.request.urlopen(req, timeout=20) as resp:
        data = resp.read()
    if not data:
        raise TelegramAPIError(f"Banner {filename} downloaded empty")
    _banner_cache[filename] = (now_mono, data)
    return data


def _choose_banner(media: dict) -> str:
    specific = str(media.get("bannerFile") or "").strip()
    if specific and specific in BANNER_FILES and not media.get("rotateBanners"):
        return specific
    if media.get("rotateBanners") or not specific:
        return random.choice(BANNER_FILES)
    return specific if specific in BANNER_FILES else random.choice(BANNER_FILES)


async def _resolve_media(
    msg_type: dict,
    override_use_image: Optional[bool],
    override_banner: Optional[str],
    settings: dict,
) -> tuple[Optional[str], Optional[str]]:
    """Returns (banner_filename or None, caption_text later)."""
    media = msg_type.get("media") if isinstance(msg_type.get("media"), dict) else {}
    mode = media.get("mode") or "none"
    use_image = override_use_image if override_use_image is not None else (mode == "banner")
    if not use_image:
        return None
    banner = override_banner or _choose_banner(media)
    return banner


def _footer_suffix(msg_type: dict, settings: dict) -> str:
    """Website/link footer appended under every message.

    Per-type footer.mode: 'global' (use settings.footerUrl when enabled),
    'custom' (use the type's own URL), 'none' (no footer).
    """
    footer = msg_type.get("footer") if isinstance(msg_type.get("footer"), dict) else {}
    mode = footer.get("mode") or "global"
    if mode == "none":
        return ""
    if mode == "custom":
        url = str(footer.get("url") or "").strip()
    else:
        if settings.get("footerEnabled") is False:
            return ""
        url = str(settings.get("footerUrl") or config.tg_messages_base_url).strip()
    return f"\n\n{url}" if url else ""


# ---------------------------------------------------------------------------
# Sending
# ---------------------------------------------------------------------------
async def _deliver(
    text: str,
    banner_filename: Optional[str],
    settings: dict,
) -> dict[str, Any]:
    """Send to the channel. Returns {'messageId': int|None, 'via': 'photo'|'text'}"""
    chat_id = config.telegram_channel_id
    if not chat_id:
        raise TelegramAPIError("Telegram channel id is not configured")

    if banner_filename:
        base_url = _banner_base_url(settings)
        try:
            image_bytes = await asyncio.to_thread(_fetch_banner, banner_filename, base_url)
        except Exception as exc:  # noqa: BLE001
            # A missing/unreachable banner must never block the message —
            # degrade to a plain text send.
            log.warning("Banner %s fetch failed (%s) — sending text only", banner_filename, exc)
            result = await asyncio.to_thread(send_message, chat_id, text[:MAX_TEXT])
            return {"messageId": result.get("message_id"), "via": "text", "banner": None, "bannerError": str(exc)[:200]}
        caption = text if len(text) <= CAPTION_LIMIT else ""
        result = await asyncio.to_thread(
            send_photo_file,
            chat_id,
            image_bytes,
            caption,
            filename=banner_filename,
            content_type="image/jpeg",
        )
        message_id = result.get("message_id")
        if len(text) > CAPTION_LIMIT:
            # Caption too long for Telegram — send the full text separately.
            text_result = await asyncio.to_thread(send_message, chat_id, text)
            message_id = text_result.get("message_id") or message_id
        return {"messageId": message_id, "via": "photo", "banner": banner_filename}

    result = await asyncio.to_thread(send_message, chat_id, text[:MAX_TEXT])
    return {"messageId": result.get("message_id"), "via": "text"}


async def _write_log(
    *,
    type_key: str,
    title: str,
    category: str,
    trigger: str,
    variant_id: Optional[str],
    snippet: str,
    delivery: dict[str, Any],
    queue_id: Any = None,
) -> None:
    try:
        await _log_col().insert_one(
            {
                "typeKey": type_key,
                "title": title,
                "category": category,
                "trigger": trigger,
                "variantId": variant_id,
                "snippet": snippet[:300],
                "via": delivery.get("via"),
                "banner": delivery.get("banner"),
                "telegramMessageId": delivery.get("messageId"),
                "queueId": str(queue_id) if queue_id else None,
                "sentAt": _now(),
                "ok": True,
            }
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("Failed to write tg_message_log entry: %s", exc)


async def _send_for_type(
    msg_type: dict,
    settings: dict,
    *,
    trigger: str,
    variant: Optional[dict] = None,
    text_override: Optional[str] = None,
    use_image: Optional[bool] = None,
    banner_override: Optional[str] = None,
    queue_id: Any = None,
) -> dict[str, Any]:
    """Render + deliver one message. Returns delivery info. Raises on failure."""
    tz = _tz_for(msg_type, settings)
    now_utc = _now()
    variant = variant or _pick_variant(msg_type)
    if variant is None and not text_override:
        raise TelegramAPIError("No enabled variants configured")

    context: dict[str, Any] = {"time": now_utc.astimezone(tz).strftime("%H:%M")}
    if (msg_type.get("dynamic") or "none") != "none":
        context.update(await _stats_for_type(msg_type, tz, now_utc))

    raw_text = text_override or (variant or {}).get("body") or ""
    text = (_render(raw_text, context).rstrip() + _footer_suffix(msg_type, settings)).strip()
    if not text:
        raise TelegramAPIError("Rendered message is empty")

    banner = await _resolve_media(msg_type, use_image, banner_override, settings)
    delivery = await _deliver(text, banner, settings)

    # Advance sequential rotation for ANY successful send — scheduled, manual
    # (Live Demo) and event triggers all share this path, so demos cycle too.
    if variant is not None and msg_type.get("rotation") != "random":
        try:
            variants = _enabled_variants(msg_type)
            if variants:
                ids = [v.get("id") for v in variants]
                sent_id = variant.get("id")
                pos = ids.index(sent_id) if sent_id in ids else int(msg_type.get("rotationIndex") or 0) % len(variants)
                await _types().update_one(
                    {"_id": msg_type["_id"]},
                    {"$set": {"rotationIndex": (pos + 1) % len(variants)}},
                )
        except Exception as exc:  # noqa: BLE001
            log.warning("rotationIndex advance failed for %s: %s", msg_type.get("key"), exc)

    await _write_log(
        type_key=str(msg_type.get("key") or ""),
        title=str(msg_type.get("title") or msg_type.get("key") or ""),
        category=str(msg_type.get("category") or ""),
        trigger=trigger,
        variant_id=(variant or {}).get("id"),
        snippet=text,
        delivery=delivery,
        queue_id=queue_id,
    )
    return delivery


# ---------------------------------------------------------------------------
# Queue processing (admin Live Demo / Send now)
# ---------------------------------------------------------------------------
async def _claim_queue_item() -> Optional[dict]:
    now = _now()
    return await _queue().find_one_and_update(
        {
            "status": "pending",
            "$or": [{"availableAt": {"$exists": False}}, {"availableAt": None}, {"availableAt": {"$lte": now}}],
        },
        {
            "$set": {"status": "sending", "updatedAt": now},
            "$inc": {"attempts": 1},
        },
        sort=[("createdAt", 1)],
        return_document=ReturnDocument.AFTER,
    )


async def _process_queue_item(item: dict, settings: dict) -> None:
    item_id = item["_id"]
    type_key = str(item.get("typeKey") or "")
    try:
        msg_type = await _types().find_one({"key": type_key})
        if not msg_type:
            raise TelegramAPIError(f"Unknown message type '{type_key}'")

        variant = None
        variant_id = item.get("variantId")
        if variant_id:
            for v in _enabled_variants(msg_type):
                if v.get("id") == variant_id:
                    variant = v
                    break
            if variant is None:
                raise TelegramAPIError("Requested variant is missing or disabled")

        delivery = await _send_for_type(
            msg_type,
            settings,
            trigger=str(item.get("trigger") or "manual"),
            variant=variant,
            text_override=item.get("textOverride"),
            use_image=item.get("useImage"),
            banner_override=item.get("bannerFile"),
            queue_id=item_id,
        )
        await _queue().update_one(
            {"_id": item_id},
            {
                "$set": {
                    "status": "sent",
                    "sentAt": _now(),
                    "telegramMessageId": delivery.get("messageId"),
                    "error": None,
                    "updatedAt": _now(),
                }
            },
        )
        log.info("Queue message %s sent for type %s", item_id, type_key)
    except TelegramRateLimitError as exc:
        retry_after = exc.retry_after if exc.retry_after and exc.retry_after > 0 else 60.0
        await _queue().update_one(
            {"_id": item_id},
            {
                "$set": {
                    "status": "pending",
                    "availableAt": _now() + timedelta(seconds=retry_after),
                    "error": str(exc)[:500],
                    "updatedAt": _now(),
                }
            },
        )
    except Exception as exc:  # noqa: BLE001
        log.warning("Queue message %s failed for type %s: %s", item_id, type_key, exc)
        await _queue().update_one(
            {"_id": item_id},
            {
                "$set": {
                    "status": "failed",
                    "error": str(exc)[:500],
                    "updatedAt": _now(),
                }
            },
        )


async def process_queue(limit: int = 5) -> int:
    settings = await _load_settings()
    processed = 0
    for _ in range(limit):
        item = await _claim_queue_item()
        if not item:
            break
        await _process_queue_item(item, settings)
        processed += 1
    return processed


# ---------------------------------------------------------------------------
# Scheduled sends
# ---------------------------------------------------------------------------
async def process_scheduled(limit: int = 10) -> int:
    settings = await _load_settings()
    if settings.get("enabled") is False:
        return 0
    now = _now()

    candidates = await _types().find({"enabled": True}).to_list(length=100)
    sent = 0
    for msg_type in candidates:
        if sent >= limit:
            break
        try:
            s = _schedule(msg_type)
            # Interval types need a persisted nextSendAt or they would
            # recompute a fresh random delay every cycle and never fire.
            if s.get("kind") == "interval" and _as_utc(msg_type.get("nextSendAt")) is None:
                hours = float(s.get("everyHours") or 12)
                jitter = float(s.get("jitterMinutes") or 0)
                spread = timedelta(minutes=random.uniform(0, jitter)) if jitter > 0 else timedelta(0)
                first_at = now + timedelta(hours=hours * random.uniform(0.2, 1.0)) + spread
                await _types().update_one({"_id": msg_type["_id"]}, {"$set": {"nextSendAt": first_at}})
                msg_type["nextSendAt"] = first_at

            if not _is_due(msg_type, settings, now):
                continue
            tz = _tz_for(msg_type, settings)
            local_now = now.astimezone(tz)

            variant = _pick_variant(msg_type)
            delivery = await _send_for_type(
                msg_type,
                settings,
                trigger="schedule",
                variant=variant,
            )

            update: dict[str, Any] = {
                "lastSentAt": now,
                "lastSentLocalDate": local_now.date().isoformat(),
                "lastSentVariantId": (variant or {}).get("id"),
                "lastTelegramMessageId": delivery.get("messageId"),
                "lastError": None,
                "updatedAt": now,
            }
            s = _schedule(msg_type)
            if s.get("kind") == "interval":
                hours = float(s.get("everyHours") or 12)
                jitter = float(s.get("jitterMinutes") or 0)
                spread = timedelta(minutes=random.uniform(-jitter, jitter)) if jitter > 0 else timedelta(0)
                nxt = now + timedelta(hours=hours) + spread
                update["nextSendAt"] = max(nxt, now + timedelta(minutes=5))
            else:
                nxt = _compute_next_send(msg_type, tz, now)
                update["nextSendAt"] = nxt

            await _types().update_one({"_id": msg_type["_id"]}, {"$set": update, "$inc": {"sendCount": 1}})
            sent += 1
            log.info("Scheduled message sent: %s (%s)", msg_type.get("key"), delivery.get("via"))
        except TelegramRateLimitError as exc:
            retry_after = exc.retry_after if exc.retry_after and exc.retry_after > 0 else 120.0
            await _types().update_one(
                {"_id": msg_type["_id"]},
                {"$set": {"nextSendAt": now + timedelta(seconds=retry_after), "lastError": str(exc)[:500], "updatedAt": now}},
            )
        except Exception as exc:  # noqa: BLE001
            log.warning("Scheduled send failed for %s: %s", msg_type.get("key"), exc)
            try:
                await _types().update_one(
                    {"_id": msg_type["_id"]},
                    {"$set": {"lastError": str(exc)[:500], "updatedAt": now}},
                )
            except Exception:  # noqa: BLE001
                pass
    return sent


# ---------------------------------------------------------------------------
# Bot lifecycle auto-events (system_update type)
# ---------------------------------------------------------------------------
async def _current_bot_state() -> str:
    try:
        active = await col("bot_configs").count_documents(
            {"status": {"$in": ["active", "starting", "running"]}}
        )
        if active:
            return "active"
        paused = await col("bot_configs").count_documents({"status": "paused"})
        if paused:
            return "paused"
        return "idle"
    except Exception as exc:  # noqa: BLE001
        log.warning("Bot state check failed: %s", exc)
        return "unknown"


def _event_for_transition(previous: Optional[str], current: str) -> Optional[str]:
    if previous is None or current == "unknown" or previous == current:
        return None
    if current == "active":
        return "resumed" if previous == "paused" else "started"
    if current == "paused":
        return "paused"
    if current == "idle":
        return "stopped"
    return None


async def process_bot_events() -> int:
    """Emit configured event variants when the aggregate bot state changes."""
    settings = await _load_settings()
    if settings.get("enabled") is False:
        return 0
    current = await _current_bot_state()
    previous = settings.get("botState")
    await _save_settings({"botState": current})

    event = _event_for_transition(previous, current)
    if not event:
        return 0

    sent = 0
    event_types = await _types().find({"enabled": True, "autoEvents": True}).to_list(length=20)
    for msg_type in event_types:
        variant = _pick_variant(msg_type, event=event)
        if variant is None:
            continue
        try:
            await _send_for_type(msg_type, settings, trigger=f"event:{event}", variant=variant)
            sent += 1
            log.info("Bot event '%s' sent via type %s", event, msg_type.get("key"))
        except Exception as exc:  # noqa: BLE001
            log.warning("Bot event send failed for %s: %s", msg_type.get("key"), exc)
    return sent


# ---------------------------------------------------------------------------
# Post-trade nudge: ~10s after a completion report (win/loss image) is
# published to the channel, fire one discipline/engagement message regardless
# of that type's configured schedule.
# ---------------------------------------------------------------------------
POST_TRADE_TYPE_KEYS = ("discipline_reminder", "motivational_quote", "market_observation")
POST_TRADE_DELAY_SEC = 10
POST_TRADE_LOOKBACK_MIN = 30


async def process_post_trade_nudges(limit: int = 3) -> int:
    settings = await _load_settings()
    if settings.get("enabled") is False:
        return 0
    now = _now()
    reports_col = col("telegram_reports")
    candidates = await reports_col.find(
        {
            "reportType": "completion",
            "telegramDeliveryStatus": "published",
            "telegramSentAt": {
                "$lte": now - timedelta(seconds=POST_TRADE_DELAY_SEC),
                "$gte": now - timedelta(minutes=POST_TRADE_LOOKBACK_MIN),
            },
            "postTradeNudgeAt": {"$exists": False},
        }
    ).sort("telegramSentAt", 1).limit(limit).to_list(length=limit)
    if not candidates:
        return 0

    types_by_key = {
        str(t.get("key")): t
        for t in await _types()
        .find({"key": {"$in": list(POST_TRADE_TYPE_KEYS)}, "enabled": True})
        .to_list(length=10)
    }
    available = [k for k in POST_TRADE_TYPE_KEYS if k in types_by_key]

    sent = 0
    for rep in candidates:
        # Claim the report so the nudge fires exactly once.
        claim = await reports_col.update_one(
            {"_id": rep["_id"], "postTradeNudgeAt": {"$exists": False}},
            {"$set": {"postTradeNudgeAt": now}, "$inc": {"postTradeNudgeAttempts": 1}},
        )
        if not claim.modified_count:
            continue
        if not available:
            continue
        key = random.choice(available)
        msg_type = types_by_key[key]
        try:
            await _send_for_type(msg_type, settings, trigger="post_trade")
            await reports_col.update_one(
                {"_id": rep["_id"]},
                {"$set": {"postTradeNudgeType": key, "postTradeNudgeError": None}},
            )
            sent += 1
            log.info("Post-trade nudge '%s' sent after report %s", key, rep.get("reportKey"))
        except Exception as exc:  # noqa: BLE001
            log.warning("Post-trade nudge failed for report %s: %s", rep.get("reportKey"), exc)
            # Allow one retry on the next cycle, then give up.
            if int(rep.get("postTradeNudgeAttempts") or 0) < 2:
                await reports_col.update_one({"_id": rep["_id"]}, {"$unset": {"postTradeNudgeAt": ""}})
            await reports_col.update_one(
                {"_id": rep["_id"]},
                {"$set": {"postTradeNudgeError": str(exc)[:300]}},
            )
    return sent


# ---------------------------------------------------------------------------
# Worker loop
# ---------------------------------------------------------------------------
async def _refresh_next_send_hints() -> None:
    """Keep nextSendAt roughly accurate for daily/weekly types so the admin UI
    can display upcoming sends. Cheap: only writes when the value changed."""
    try:
        settings = await _load_settings()
        now = _now()
        docs = await _types().find(
            {"enabled": True, "schedule.kind": {"$in": ["daily", "weekly"]}}
        ).to_list(length=50)
        for doc in docs:
            tz = _tz_for(doc, settings)
            nxt = _compute_next_send(doc, tz, now)
            current = _as_utc(doc.get("nextSendAt"))
            if nxt and (current is None or abs((nxt - current).total_seconds()) > 60):
                await _types().update_one({"_id": doc["_id"]}, {"$set": {"nextSendAt": nxt}})
    except Exception as exc:  # noqa: BLE001
        log.warning("nextSendAt refresh failed: %s", exc)


async def scheduler_worker_loop() -> None:
    """Long-running scheduler. Never allowed to crash the worker."""
    from status import WORKER_ID

    log.info("Telegram message scheduler starting (loop=%ss)", config.tg_scheduler_loop_sec)
    while True:
        try:
            if config.tg_scheduler_enabled and config.telegram_bot_token and config.telegram_channel_id:
                await _save_settings({"workerId": WORKER_ID, "workerUpdatedAt": _now()})
                await process_queue()
                await process_bot_events()
                await process_post_trade_nudges()
                await process_scheduled()
                await _refresh_next_send_hints()
            await asyncio.sleep(max(5.0, config.tg_scheduler_loop_sec))
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            log.exception("Message scheduler cycle failed: %s", exc)
            await asyncio.sleep(max(5.0, config.tg_scheduler_loop_sec))
