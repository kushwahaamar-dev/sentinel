"""/status returns a fixed window of the latest 50 logs; the frontend relies on ids to spot new rows."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone

import httpx
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import sessionmaker
from sqlmodel import SQLModel

from backend import main
from backend.database import SentinelLog


def test_status_window_slides_with_increasing_ids(monkeypatch, tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'logs.db'}")
    maker = sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async def get_session():
        async with maker() as session:
            yield session

    monkeypatch.setattr(main, "get_session", get_session)

    async def run():
        async with engine.begin() as conn:
            await conn.run_sync(SQLModel.metadata.create_all)
        start = datetime.now(timezone.utc)
        async with maker() as session:
            for i in range(60):
                session.add(SentinelLog(text=f"log {i}", status="ok", timestamp=start + timedelta(seconds=i)))
            await session.commit()
        transport = httpx.ASGITransport(app=main.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            return (await c.get("/status")).json()["logs"]

    logs = asyncio.run(run())
    assert [l["text"] for l in logs] == [f"log {i}" for i in range(10, 60)]
    ids = [l["id"] for l in logs]
    assert ids == sorted(ids) and len(set(ids)) == 50
    assert ids[-1] == 60
