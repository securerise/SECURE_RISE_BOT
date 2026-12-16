"""MongoDB connection and collection index management (Motor async driver)."""
from __future__ import annotations

from motor.motor_asyncio import AsyncIOMotorClient, AsyncIOMotorCollection, AsyncIOMotorDatabase

from config import config
from logging_config import get_logger

log = get_logger("database")

_client: AsyncIOMotorClient | None = None
_db: AsyncIOMotorDatabase | None = None


def get_client() -> AsyncIOMotorClient:
    global _client
    if _client is None:
        _client = AsyncIOMotorClient(config.mongodb_uri, serverSelectionTimeoutMS=10000)
    return _client


def get_db() -> AsyncIOMotorDatabase:
    global _db
    if _db is None:
        _db = get_client()[config.mongodb_db]
    return _db


def col(name: str) -> AsyncIOMotorCollection:
    return get_db()[name]


async def ping() -> None:
    await get_client().admin.command("ping")
    log.info("Connected to MongoDB (%s)", config.mongodb_db)


async def ensure_indexes() -> None:
    """Create all required collections' indexes. Safe to run repeatedly."""
    db = get_db()

    await db["market_instruments"].create_index("symbol", unique=True)

    t = db["market_ticks"]
    await t.create_index("tickId", unique=True)
    await t.create_index([("symbol", 1), ("epochMs", -1)])
    await t.create_index("epochMs")
    await t.create_index("createdAt", expireAfterSeconds=60 * 60 * 24 * 30)

    d = db["delayed_market_ticks"]
    await d.create_index("sourceTickId", unique=True)
    await d.create_index("publishedAt")
    await d.create_index([("symbol", 1), ("sourceEpochMs", 1)])
    await d.create_index("publishAt")

    c = db["market_candles"]
    await c.create_index(
        [("symbol", 1), ("timeframeSec", 1), ("openTime", 1)], unique=True
    )

    await db["market_status"].create_index("key", unique=True)
    await db["worker_leases"].create_index("name", unique=True)
    await db["worker_leases"].create_index("expiresAt")

    bc = db["bot_configs"]
    await bc.create_index([("userId", 1), ("accountMode", 1)], unique=True)
    await bc.create_index([("accountMode", 1), ("status", 1)])

    bt = db["bot_transactions"]
    await bt.create_index("idempotencyKey", unique=True)
    await bt.create_index([("userId", 1), ("createdAt", -1)])
    await bt.create_index([("userId", 1), ("accountType", 1)])
    await bt.create_index("botRunId")
    await bt.create_index("instrument")
    await bt.create_index("status")

    bl = db["bot_ledger"]
    await bl.create_index("idempotencyKey", unique=True)
    await bl.create_index([("userId", 1), ("createdAt", -1)])
    await bl.create_index("accountType")

    ba = db["bot_activity_logs"]
    await ba.create_index([("userId", 1), ("createdAt", -1)])
    await ba.create_index("botRunId")
    await ba.create_index("createdAt", expireAfterSeconds=60 * 60 * 24 * 180)

    ab = db["auto_bot_configs"]
    await ab.create_index("userId", unique=True)
    await ab.create_index("enabled")

    tr = db["telegram_reports"]
    await tr.create_index("reportKey", unique=True)
    await tr.create_index([("reportType", 1), ("userId", 1), ("createdAt", -1)])
    await tr.create_index([("status", 1), ("createdAt", -1)])
    await tr.create_index([("userId", 1), ("accountMode", 1), ("botRunId", 1)])
    await tr.create_index("telegramMessageId", sparse=True)

    await db["telegram_report_settings"].create_index("key", unique=True)

    # Scheduled Telegram channel messages
    tm = db["tg_message_types"]
    await tm.create_index("key", unique=True)
    await tm.create_index([("enabled", 1), ("schedule.kind", 1)])

    tq = db["tg_message_queue"]
    await tq.create_index([("status", 1), ("availableAt", 1)])
    await tq.create_index("createdAt", expireAfterSeconds=60 * 60 * 24 * 7)

    tl = db["tg_message_log"]
    await tl.create_index([("typeKey", 1), ("sentAt", -1)])
    await tl.create_index("sentAt", expireAfterSeconds=60 * 60 * 24 * 180)

    await db["tg_scheduler_settings"].create_index("key", unique=True)

    tgs = db["tg_bot_sessions"]
    await tgs.create_index("telegramId", unique=True)
    await tgs.create_index("userId", sparse=True)

    tp = db["tg_trade_progress"]
    await tp.create_index("key", unique=True)
    await tp.create_index([("userId", 1), ("accountMode", 1), ("botRunId", 1)])
    await tp.create_index([("status", 1), ("updatedAt", 1)])

    # GridFS bucket collections for report images (bucket: telegram_report_images)
    await db["telegram_report_images.files"].create_index("metadata.reportKey")
    await db["telegram_report_images.files"].create_index("metadata.imageHash")
    await db["telegram_report_images.chunks"].create_index("files_id")

    log.info("MongoDB indexes ensured on db '%s'", config.mongodb_db)
