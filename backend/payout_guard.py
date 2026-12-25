"""Admin authentication and the real-payout ledger.

Real transactions need an admin token (SENTINEL_ADMIN_TOKEN) and are recorded
in a ledger *before* they are sent, so a crash between send and record can
never lead to a silent second payment for the same event.

Ledger row states for a real payout:
- "pending": intent written, outcome unknown. Either the send is still in
  flight, it failed in a way that cannot prove nothing was broadcast, or the
  process died. No tx hash. It is never retried automatically: while any
  pending row exists, all real payouts are halted until an operator checks
  the chain and calls resolve_intent().
- "sent": the transaction hash is stored.

Mock payouts never touch the ledger, so they cannot block a real payout.
"""
from __future__ import annotations

import asyncio
import hmac
import logging
import os
import weakref
from datetime import datetime, timezone
from typing import Optional

from fastapi import Header, HTTPException
from sqlmodel import Field, SQLModel, select

from backend.database import get_session

logger = logging.getLogger(__name__)

ADMIN_TOKEN_ENV = "SENTINEL_ADMIN_TOKEN"


class PayoutIntent(SQLModel, table=True):
    id: Optional[int] = Field(default=None, primary_key=True)
    event_id: str = Field(index=True, unique=True)
    status: str = "pending"  # "pending" | "sent"
    amount_usdc: str
    to_address: str
    tx_hash: Optional[str] = None
    created_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))
    updated_at: datetime = Field(default_factory=lambda: datetime.now(timezone.utc))


class PayoutOutcomeUnknown(Exception):
    """A send was attempted but we cannot prove whether it was broadcast."""


def _admin_token() -> Optional[str]:
    return os.environ.get(ADMIN_TOKEN_ENV) or None


def token_matches(supplied: Optional[str]) -> bool:
    """Constant-time comparison. False if nothing is configured (fail closed)."""
    expected = _admin_token()
    if expected is None or supplied is None:
        return False
    return hmac.compare_digest(supplied.encode("utf-8"), expected.encode("utf-8"))


async def require_admin(x_admin_token: Optional[str] = Header(default=None)) -> None:
    """Dependency for routes that always need the admin token."""
    if _admin_token() is None:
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


_locks: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock]" = weakref.WeakKeyDictionary()


def payout_lock() -> asyncio.Lock:
    """The one lock held from the vault balance read through the recorded payout.

    All payout code runs on the event loop (nothing is dispatched to threads),
    so an asyncio lock is sufficient. Kept per loop so it also works across
    test event loops.
    """
    loop = asyncio.get_running_loop()
    lock = _locks.get(loop)
    if lock is None:
        lock = _locks[loop] = asyncio.Lock()
    return lock


async def payout_block_reason(event_id: str) -> Optional[str]:
    """Why a real payout for this event must not be sent right now, if any."""
    async for session in get_session():
        rows = (await session.execute(select(PayoutIntent))).scalars().all()
        for row in rows:
            if row.event_id == event_id:
                return "duplicate_event" if row.status == "sent" else "payout_pending_review"
        if any(row.status == "pending" for row in rows):
            return "payout_halted_pending_review"
    return None


async def begin_intent(event_id: str, amount_usdc: str, to_address: str) -> int:
    async for session in get_session():
        intent = PayoutIntent(event_id=event_id, amount_usdc=amount_usdc, to_address=to_address)
        session.add(intent)
        await session.commit()
        return intent.id
    raise RuntimeError("no database session")


async def mark_sent(intent_id: int, tx_hash: str) -> None:
    async for session in get_session():
        intent = await session.get(PayoutIntent, intent_id)
        intent.status = "sent"
        intent.tx_hash = tx_hash
        intent.updated_at = datetime.now(timezone.utc)
        session.add(intent)
        await session.commit()


async def list_pending() -> list[dict]:
    async for session in get_session():
        rows = (await session.execute(select(PayoutIntent).where(PayoutIntent.status == "pending"))).scalars().all()
        return [
            {
                "event_id": r.event_id,
                "amount_usdc": r.amount_usdc,
                "to_address": r.to_address,
                "created_at": r.created_at.isoformat(),
            }
            for r in rows
        ]
    return []


async def resolve_intent(event_id: str, tx_hash: Optional[str] = None) -> None:
    """Operator step after checking the chain for a pending payout.

    With a tx_hash the payout is marked sent. Without one the intent is
    deleted, which is only correct if the chain shows nothing was sent; the
    event can then be paid again.
    """
    async for session in get_session():
        row = (await session.execute(select(PayoutIntent).where(PayoutIntent.event_id == event_id))).scalars().first()
        if row is None:
            raise KeyError(event_id)
        if tx_hash:
            row.status = "sent"
            row.tx_hash = tx_hash
            row.updated_at = datetime.now(timezone.utc)
            session.add(row)
        else:
            await session.delete(row)
        await session.commit()
