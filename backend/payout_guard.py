"""Admin authentication, the real-payout ledger, and held events.

Real transactions need an admin token (SENTINEL_ADMIN_TOKEN) and only ever
cover events the server ingested itself. Every real payout goes through the
ledger table (PayoutIntent) in this order:

1. begin_intent: one atomic INSERT that checks, inside the database, that no
   other payout is in flight, that this event has no active row, and that the
   vault has room. The row starts as "pending".
2. The transaction is broadcast and its hash is written onto the pending row.
3. finalize_sent: after a successful receipt the row becomes "sent" and the
   event row (what the dashboard shows) is written in the same commit.

Row states:
- "pending": money may have moved or may still move. Counts as spent, and
  halts all other real payouts until an operator resolves it.
- "sent": paid. Counts as spent. Never deleted or reopened.
- "failed": known not paid (failed before broadcast, reverted, or an operator
  checked the chain). Does not count; the event may be tried again.

Mock payouts never touch the ledger, so they cannot block a real payout.
"""
from __future__ import annotations

import asyncio
import hmac
import json
import logging
import re
import weakref
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from typing import Any, Optional

from fastapi import Header, HTTPException
from sqlalchemy import Index, text, update
from sqlalchemy.exc import IntegrityError
from sqlmodel import Field, SQLModel, select

from backend.config import get_admin_token, get_near_match_limits
from backend.database import SentinelEventDB, get_session
from backend.policy import distance_km

logger = logging.getLogger(__name__)

ADMIN_TOKEN_ENV = "SENTINEL_ADMIN_TOKEN"
MOCK_TX = "0x" + "e" * 64
TX_HASH_RE = re.compile(r"^0x[0-9a-fA-F]{64}$")


def _now() -> datetime:
    """Naive UTC, which is what SQLite stores."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _stamp(value: datetime) -> str:
    return value.strftime("%Y-%m-%d %H:%M:%S.%f")


class PayoutIntent(SQLModel, table=True):
    __table_args__ = (
        Index("uq_payoutintent_active_event", "event_id", unique=True, sqlite_where=text("status IN ('pending', 'sent')")),
        Index("uq_payoutintent_tx_hash", "tx_hash", unique=True, sqlite_where=text("tx_hash IS NOT NULL")),
    )

    id: Optional[int] = Field(default=None, primary_key=True)
    event_id: str = Field(index=True)
    status: str = "pending"  # "pending" | "sent" | "failed"
    amount_usdc: str
    amount_units: int
    to_address: str
    tx_hash: Optional[str] = None
    bucket: str = ""
    lat: float = 0.0
    lon: float = 0.0
    event_json: str = "{}"  # fields for the dashboard's event row, written when the payout is final
    note: Optional[str] = None
    created_at: datetime = Field(default_factory=_now)
    updated_at: datetime = Field(default_factory=_now)


class PayoutHold(SQLModel, table=True):
    """An event the server will not pay until an admin confirms it."""

    id: Optional[int] = Field(default=None, primary_key=True)
    event_key: str = Field(index=True, unique=True)
    status: str = "held"  # "held" | "confirmed"
    reason: str
    matched_event_id: Optional[str] = None
    disaster_type: str = ""
    description: str = ""
    lat: float = 0.0
    lon: float = 0.0
    created_at: datetime = Field(default_factory=_now)


class PayoutRefused(Exception):
    """A real payout must not start. The message is the status returned to the caller."""


class ResolveRefused(Exception):
    """An operator action that would be unsafe or does not apply."""


def _normal_hash(tx_hash: str) -> str:
    return tx_hash.lower()


def _near_match(rows, bucket: str, lat: float, lon: float) -> Optional[str]:
    """The event id of a paid or pending payout of the same kind, close by and recent. Limits come from settings."""
    km, hours = get_near_match_limits()
    cutoff = _now() - timedelta(hours=hours)
    for row in rows:
        if row.bucket == bucket and row.created_at >= cutoff and distance_km((lat, lon), (row.lat, row.lon)) <= km:
            return row.event_id
    return None


# ---- admin auth -----------------------------------------------------------

def token_matches(supplied: Optional[str]) -> bool:
    """Constant-time comparison. False if nothing is configured (fail closed)."""
    expected = get_admin_token()
    if expected is None or supplied is None:
        return False
    return hmac.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8"))


async def require_admin(x_admin_token: Optional[str] = Header(default=None)) -> None:
    """Dependency for routes that always need the admin token."""
    if get_admin_token() is None:
        raise HTTPException(status_code=503, detail="Admin actions are disabled: SENTINEL_ADMIN_TOKEN is not set")
    if not token_matches(x_admin_token):
        raise HTTPException(status_code=401, detail="Invalid or missing admin token")


async def optional_admin(x_admin_token: Optional[str] = Header(default=None)) -> bool:
    """Dependency for routes that stay public but may unlock real payouts.

    No token: demo caller, returns False. A token that does not match is
    rejected rather than quietly downgraded, so a typo is noticed.
    """
    if x_admin_token is None:
        return False
    if not token_matches(x_admin_token):
        raise HTTPException(status_code=401, detail="Invalid admin token")
    return True


# ---- in-process serialization ---------------------------------------------

_locks: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock]" = weakref.WeakKeyDictionary()


def payout_lock() -> asyncio.Lock:
    """Serializes payouts inside this process, from the balance read through the final record.

    The slow work (AI call, broadcast, receipt wait) runs in threads while the
    lock is held, so the event loop stays free. Other processes are held back
    by the database itself (see begin_intent), not by this lock. Kept per loop
    so it also works across test event loops.
    """
    loop = asyncio.get_running_loop()
    lock = _locks.get(loop)
    if lock is None:
        lock = _locks[loop] = asyncio.Lock()
    return lock


# ---- balance the real payouts are gated on --------------------------------

_INTENT = PayoutIntent.__tablename__
_EVENTS = SentinelEventDB.__tablename__

# Micro-USDC spent by real payouts: ledger rows that are sent or pending, plus
# real payouts recorded as events before the ledger existed. Mock rows
# (MOCK_TX) are never counted.
_SPENT_UNITS_SQL = f"""(
    (SELECT COALESCE(SUM(amount_units), 0) FROM {_INTENT} WHERE status IN ('pending', 'sent'))
  + (SELECT COALESCE(SUM(CAST(ROUND(CAST(payout_amount AS REAL) * 1000000) AS INTEGER)), 0)
       FROM {_EVENTS}
      WHERE payout_tx IS NOT NULL AND payout_tx != :mock_tx
        AND payout_tx NOT IN (SELECT tx_hash FROM {_INTENT} WHERE tx_hash IS NOT NULL))
)"""


def budget_units(vault_usdc: float) -> int:
    return int(Decimal(str(vault_usdc)) * 1_000_000)


async def real_vault_balance_usdc(vault_usdc: float) -> float:
    """What the vault has left for real payouts. Ignores mock rows."""
    async for session in get_session():
        spent = (await session.execute(text(f"SELECT {_SPENT_UNITS_SQL}"), {"mock_tx": MOCK_TX})).scalar_one()
        return max(0.0, float(Decimal(budget_units(vault_usdc) - int(spent)) / 1_000_000))
    raise RuntimeError("no database session")


# ---- admission checks -----------------------------------------------------

async def payout_block_reason(
    event_key: str,
    *,
    stable: bool,
    bucket: str,
    lat: float,
    lon: float,
    disaster_type: str,
    description: str,
) -> Optional[str]:
    """Why a real payout for this event must not start right now, if any.

    Events without a stable feed id, and events that closely match a paid or
    pending one, are recorded as held and wait for an admin to confirm them.
    """
    async for session in get_session():
        rows = (
            (await session.execute(select(PayoutIntent).where(PayoutIntent.status.in_(("pending", "sent")))))
            .scalars()
            .all()
        )
        for row in rows:
            if row.event_id == event_key:
                return "duplicate_event" if row.status == "sent" else "payout_pending_review"
        if any(row.status == "pending" for row in rows):
            return "payout_halted_pending_review"

        hold = (await session.execute(select(PayoutHold).where(PayoutHold.event_key == event_key))).scalars().first()
        if hold is not None and hold.status == "confirmed":
            return None

        reason: Optional[str] = None
        matched: Optional[str] = None
        if not stable:
            reason = "no_stable_feed_id"
        else:
            matched = _near_match(rows, bucket, lat, lon)
            if matched:
                reason = "near_match"
        if reason is None:
            return None

        if hold is None:
            session.add(
                PayoutHold(
                    event_key=event_key,
                    reason=reason,
                    matched_event_id=matched,
                    disaster_type=disaster_type,
                    description=description[:500],
                    lat=lat,
                    lon=lon,
                )
            )
            await session.commit()
        return "held_for_confirmation"
    return None


async def list_held() -> list[dict]:
    async for session in get_session():
        rows = (await session.execute(select(PayoutHold).where(PayoutHold.status == "held"))).scalars().all()
        return [
            {
                "event_key": r.event_key,
                "reason": r.reason,
                "matched_event_id": r.matched_event_id,
                "disaster_type": r.disaster_type,
                "description": r.description,
                "location": [r.lat, r.lon],
                "created_at": r.created_at.isoformat(),
            }
            for r in rows
        ]
    return []


async def confirm_hold(event_key: str) -> None:
    """Admin approval for one held event. The next real run of that event may pay it (once)."""
    async for session in get_session():
        hold = (await session.execute(select(PayoutHold).where(PayoutHold.event_key == event_key))).scalars().first()
        if hold is None:
            raise KeyError(event_key)
        hold.status = "confirmed"
        session.add(hold)
        await session.commit()


# ---- ledger writes --------------------------------------------------------

_RESERVE_SQL = f"""
INSERT INTO {_INTENT}
    (event_id, status, amount_usdc, amount_units, to_address, bucket, lat, lon, event_json, created_at, updated_at)
SELECT :event_id, 'pending', :amount_usdc, :units, :to_address, :bucket, :lat, :lon, :event_json, :now, :now
WHERE NOT EXISTS (SELECT 1 FROM {_INTENT} WHERE status = 'pending')
  AND NOT EXISTS (SELECT 1 FROM {_INTENT} WHERE event_id = :event_id AND status IN ('pending', 'sent'))
  AND {_SPENT_UNITS_SQL} + :units <= :budget
"""


async def begin_intent(
    event_key: str,
    *,
    amount_usdc: str,
    amount_units: int,
    to_address: str,
    bucket: str,
    lat: float,
    lon: float,
    event_fields: dict[str, Any],
    vault_usdc: float,
    disaster_type: str = "",
    description: str = "",
) -> int:
    """Reserve the payout in the database, atomically. Raises PayoutRefused if it must not go ahead.

    Everything runs in one write transaction (BEGIN IMMEDIATE), so two
    processes sharing the file are taken one after the other: the checks of
    the second see the first one's row. The checks are, in order: same event,
    another payout in flight, vault room, and a close match to a paid or
    pending payout (recorded as a hold, which an admin can confirm).
    """
    params = {
        "event_id": event_key,
        "amount_usdc": amount_usdc,
        "units": amount_units,
        "to_address": to_address,
        "bucket": bucket,
        "lat": lat,
        "lon": lon,
        "event_json": json.dumps(event_fields),
        "now": _stamp(_now()),
        "budget": budget_units(vault_usdc),
        "mock_tx": MOCK_TX,
    }
    async for session in get_session():
        try:
            await session.execute(text("BEGIN IMMEDIATE"))
            active = (await session.execute(select(PayoutIntent).where(PayoutIntent.status.in_(("pending", "sent"))))).scalars().all()
            for row in active:
                if row.event_id == event_key:
                    raise PayoutRefused("duplicate_event" if row.status == "sent" else "payout_pending_review")
            if any(row.status == "pending" for row in active):
                raise PayoutRefused("payout_halted_pending_review")
            spent = (await session.execute(text(f"SELECT {_SPENT_UNITS_SQL}"), {"mock_tx": MOCK_TX})).scalar_one()
            if int(spent) + amount_units > params["budget"]:
                raise PayoutRefused("insufficient_vault")

            hold = (await session.execute(select(PayoutHold).where(PayoutHold.event_key == event_key))).scalars().first()
            if hold is None or hold.status != "confirmed":
                matched = _near_match(active, bucket, lat, lon)
                if matched:
                    if hold is None:
                        session.add(
                            PayoutHold(
                                event_key=event_key,
                                reason="near_match",
                                matched_event_id=matched,
                                disaster_type=disaster_type,
                                description=description[:500],
                                lat=lat,
                                lon=lon,
                            )
                        )
                    await session.commit()
                    raise PayoutRefused("held_for_confirmation")

            result = await session.execute(text(_RESERVE_SQL), params)
            if result.rowcount != 1:
                raise PayoutRefused("insufficient_vault")
            row = (
                (
                    await session.execute(
                        select(PayoutIntent).where(PayoutIntent.event_id == event_key, PayoutIntent.status == "pending")
                    )
                )
                .scalars()
                .first()
            )
            await session.commit()
            return row.id
        except PayoutRefused:
            await session.rollback()
            raise
        except IntegrityError as exc:
            await session.rollback()
            raise PayoutRefused("duplicate_event") from exc
        except BaseException:
            await session.rollback()
            raise
    raise RuntimeError("no database session")


async def _change_status(session, intent_id: int, new_status: str, *, tx_hash: Optional[str], note: Optional[str]) -> None:
    """Move a pending row to a final state. Fails if another actor already moved it."""
    values: dict[str, Any] = {"status": new_status, "updated_at": _now()}
    if tx_hash is not None:
        values["tx_hash"] = tx_hash
    if note is not None:
        values["note"] = note
    result = await session.execute(
        update(PayoutIntent).where(PayoutIntent.id == intent_id, PayoutIntent.status == "pending").values(**values)
    )
    if result.rowcount != 1:
        await session.rollback()
        raise ResolveRefused("payout is not pending")


async def _hash_used_elsewhere(session, tx_hash: str, intent_id: int) -> bool:
    other = (
        await session.execute(
            select(PayoutIntent.id).where(PayoutIntent.tx_hash == tx_hash, PayoutIntent.id != intent_id)
        )
    ).first()
    return other is not None


async def record_broadcast(intent_id: int, tx_hash: str) -> None:
    """Write the hash onto the still-pending row as soon as it is known. A hash already on another payout is refused."""
    tx_hash = _normal_hash(tx_hash)
    async for session in get_session():
        if await _hash_used_elsewhere(session, tx_hash, intent_id):
            raise ResolveRefused(f"transaction hash {tx_hash} is already recorded on another payout")
        try:
            await session.execute(
                update(PayoutIntent)
                .where(PayoutIntent.id == intent_id, PayoutIntent.status == "pending")
                .values(tx_hash=tx_hash, updated_at=_now())
            )
            await session.commit()
        except IntegrityError as exc:
            await session.rollback()
            raise ResolveRefused(f"transaction hash {tx_hash} is already recorded on another payout") from exc


async def mark_failed(intent_id: int, note: str) -> None:
    async for session in get_session():
        await _change_status(session, intent_id, "failed", tx_hash=None, note=note)
        await session.commit()


async def finalize_sent(intent_id: int, tx_hash: str) -> None:
    """Mark paid and write the dashboard's event row in one commit, so neither can be lost alone."""
    tx_hash = _normal_hash(tx_hash)
    async for session in get_session():
        intent = await session.get(PayoutIntent, intent_id)
        if intent is None:
            raise KeyError(intent_id)
        if await _hash_used_elsewhere(session, tx_hash, intent_id):
            raise ResolveRefused(f"transaction hash {tx_hash} is already recorded on another payout")
        await _change_status(session, intent_id, "sent", tx_hash=tx_hash, note=None)
        fields = json.loads(intent.event_json)
        session.add(
            SentinelEventDB(
                **fields,
                processed=True,
                payout_tx=tx_hash,
                payout_amount=intent.amount_usdc,
                payout_timestamp=_now(),
            )
        )
        try:
            await session.commit()
        except IntegrityError as exc:
            await session.rollback()
            raise ResolveRefused(f"transaction hash {tx_hash} is already recorded on another payout") from exc


async def list_pending() -> list[dict]:
    async for session in get_session():
        rows = (await session.execute(select(PayoutIntent).where(PayoutIntent.status == "pending"))).scalars().all()
        return [
            {
                "event_id": r.event_id,
                "amount_usdc": r.amount_usdc,
                "to_address": r.to_address,
                "tx_hash": r.tx_hash,
                "created_at": r.created_at.isoformat(),
            }
            for r in rows
        ]
    return []


async def pending_details(event_id: str) -> dict:
    """Recipient, amount and broadcast hash (if any) of the event's pending row. KeyError if there is no pending row."""
    async for session in get_session():
        row = (
            (await session.execute(select(PayoutIntent).where(PayoutIntent.event_id == event_id, PayoutIntent.status == "pending")))
            .scalars()
            .first()
        )
        if row is None:
            raise KeyError(event_id)
        return {"to_address": row.to_address, "amount_units": row.amount_units, "tx_hash": row.tx_hash}
    raise RuntimeError("no database session")


async def resolve_intent(event_id: str, tx_hash: Optional[str] = None, *, reverted_hash: Optional[str] = None) -> None:
    """Operator step after checking the chain for a pending payout.

    With a tx_hash the payout is recorded as sent (ledger and dashboard).
    Without one it is recorded as failed, which is only correct if the chain
    shows nothing was sent; the event can then be paid again. A row that
    already has a broadcast hash can only be closed that way when the caller
    proved that exact transaction reverted (reverted_hash). Rows that are
    already sent or failed are never changed. A hash used by another payout is refused.
    """
    if tx_hash is not None and not TX_HASH_RE.match(tx_hash):
        raise ResolveRefused("tx_hash must be 0x followed by 64 hex characters")
    if tx_hash is not None:
        tx_hash = _normal_hash(tx_hash)
    async for session in get_session():
        row = (
            (await session.execute(select(PayoutIntent).where(PayoutIntent.event_id == event_id, PayoutIntent.status != "failed")))
            .scalars()
            .first()
        )
        if row is None:
            raise KeyError(event_id)
        if row.status != "pending":
            raise ResolveRefused(f"payout is already {row.status}; it cannot be changed")
        if tx_hash is not None and row.tx_hash and row.tx_hash.lower() != tx_hash:
            raise ResolveRefused(f"this payout was broadcast as {row.tx_hash}, not {tx_hash}")
        if tx_hash is not None and await _hash_used_elsewhere(session, tx_hash, row.id):
            raise ResolveRefused(f"transaction hash {tx_hash} is already recorded on another payout")
        if tx_hash is None and row.tx_hash and (reverted_hash is None or reverted_hash.lower() != row.tx_hash.lower()):
            raise ResolveRefused(
                f"this payout was broadcast as {row.tx_hash}; it can only be closed as not sent once that transaction is shown to have reverted"
            )
        intent_id = row.id
    if tx_hash is not None:
        await finalize_sent(intent_id, tx_hash)
    else:
        await mark_failed(intent_id, "operator confirmed nothing was sent" if reverted_hash is None else f"reverted: {reverted_hash}")
