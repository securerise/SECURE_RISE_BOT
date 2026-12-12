"""Financial ledger + trading balance updates.

Rules:
- account_type "demo" touches users.demoTradingBalance only.
- account_type "live" touches users.liveTradingBalance only.
- The two balances are never mixed.
- Every balance movement writes a bot_ledger entry with an idempotency key.
- Balance + ledger are written inside a MongoDB transaction when the
  deployment supports it (replica set / Atlas); falls back to ordered ops.
"""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal, ROUND_HALF_UP
from typing import Optional

from pymongo import ReturnDocument
from pymongo.errors import DuplicateKeyError, OperationFailure

from database import col, get_client
from logging_config import get_logger

log = get_logger("ledger")

LEDGER = "bot_ledger"
USERS = "users"


def _money(d: Decimal) -> float:
    return float(d.quantize(Decimal("0.00000001"), rounding=ROUND_HALF_UP))


def _ledger_doc(*, user_id, user_oid, account_type, entry_type, amount,
                balance_before, balance_after, reference_id, idempotency_key):
    return {
        "userId": user_id,
        "userOid": user_oid,
        "accountType": account_type,
        "entryType": entry_type,
        "amount": _money(amount),
        "amountDecimal": str(amount),
        "balanceBefore": _money(balance_before),
        "balanceAfter": _money(balance_after),
        "referenceId": reference_id,
        "idempotencyKey": idempotency_key,
        "createdAt": datetime.now(timezone.utc),
    }


async def _with_transaction(fn):
    """Run fn(session) inside a Mongo transaction; fall back to fn(None)."""
    client = get_client()
    try:
        async with await client.start_session() as session:
            async with session.start_transaction():
                return await fn(session)
    except (OperationFailure, RuntimeError) as exc:
        msg = str(exc).lower()
        if "transaction" in msg or "replica" in msg or "standalone" in msg:
            log.warning("Transactions unsupported (%s); using fallback path", exc)
            return await fn(None)
        raise


async def append_ledger(
    *, user_id: str, user_oid, account_type: str, entry_type: str,
    amount: Decimal, balance_before: Decimal, balance_after: Decimal,
    reference_id: str, idempotency_key: str, session=None,
) -> bool:
    doc = _ledger_doc(
        user_id=user_id, user_oid=user_oid, account_type=account_type,
        entry_type=entry_type, amount=amount, balance_before=balance_before,
        balance_after=balance_after, reference_id=reference_id,
        idempotency_key=idempotency_key,
    )
    try:
        await col(LEDGER).insert_one(doc, session=session)
        return True
    except DuplicateKeyError:
        return False


BALANCE_FIELDS = {"demo": "demoTradingBalance", "live": "liveTradingBalance"}


def _balance_field(account_type: str) -> str:
    try:
        return BALANCE_FIELDS[account_type]
    except KeyError:
        raise ValueError(f"unknown account_type: {account_type}")


async def get_balance(user_oid, account_type: str = "demo") -> Decimal:
    field = _balance_field(account_type)
    user = await col(USERS).find_one({"_id": user_oid}, {field: 1})
    if not user:
        raise LookupError("user not found")
    return Decimal(str(user.get(field) or 0))


async def get_demo_balance(user_oid) -> Decimal:
    return await get_balance(user_oid, "demo")


async def _debit_op(session, *, user_oid, field: str, amount_f: float):
    return await col(USERS).find_one_and_update(
        {"_id": user_oid, field: {"$gte": amount_f}},
        {
            "$inc": {field: -amount_f},
            "$set": {"updatedAt": datetime.now(timezone.utc)},
        },
        return_document=ReturnDocument.AFTER,
        session=session,
    )


async def debit_stake(
    *, user_id: str, user_oid, amount: Decimal, reference_id: str,
    idempotency_key: str, account_type: str = "demo",
) -> Optional[Decimal]:
    """Atomically debit the account balance if sufficient funds.
    Returns balance after debit, or None if insufficient."""
    field = _balance_field(account_type)
    amount_f = _money(amount)

    async def op(session):
        res = await _debit_op(session, user_oid=user_oid, field=field, amount_f=amount_f)
        if res is None:
            return None
        after = Decimal(str(res.get(field, 0)))
        before = after + amount
        wrote = await append_ledger(
            user_id=user_id, user_oid=user_oid, account_type=account_type,
            entry_type="stake_debit", amount=-amount,
            balance_before=before, balance_after=after,
            reference_id=reference_id, idempotency_key=idempotency_key,
            session=session,
        )
        if not wrote:
            log.info("Ledger entry already existed for %s", idempotency_key)
        return after

    return await _with_transaction(op)


async def debit_demo_stake(**kwargs) -> Optional[Decimal]:
    kwargs.setdefault("account_type", "demo")
    return await debit_stake(**kwargs)


async def credit_payout(
    *, user_id: str, user_oid, amount: Decimal, reference_id: str,
    idempotency_key: str, account_type: str = "demo",
) -> Optional[Decimal]:
    """Atomically credit the account balance (winning payout)."""
    field = _balance_field(account_type)
    amount_f = _money(amount)
    if amount_f <= 0:
        return await get_balance(user_oid, account_type)

    async def op(session):
        res = await col(USERS).find_one_and_update(
            {"_id": user_oid},
            {
                "$inc": {field: amount_f},
                "$set": {"updatedAt": datetime.now(timezone.utc)},
            },
            return_document=ReturnDocument.AFTER,
            session=session,
        )
        if res is None:
            return None
        after = Decimal(str(res.get(field, 0)))
        before = after - amount
        await append_ledger(
            user_id=user_id, user_oid=user_oid, account_type=account_type,
            entry_type="payout_credit", amount=amount,
            balance_before=before, balance_after=after,
            reference_id=reference_id, idempotency_key=idempotency_key,
            session=session,
        )
        return after

    return await _with_transaction(op)


async def credit_demo_payout(**kwargs) -> Optional[Decimal]:
    kwargs.setdefault("account_type", "demo")
    return await credit_payout(**kwargs)


async def record_loss_settlement(
    *, user_id: str, user_oid, stake: Decimal, reference_id: str,
    idempotency_key: str, account_type: str = "demo",
) -> None:
    """Audit entry for a lost contract (no balance change — stake was
    already debited at open)."""
    before = await get_balance(user_oid, account_type)
    await append_ledger(
        user_id=user_id, user_oid=user_oid, account_type=account_type,
        entry_type="loss_settlement", amount=Decimal("0"),
        balance_before=before, balance_after=before,
        reference_id=reference_id, idempotency_key=idempotency_key,
    )
