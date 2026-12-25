"""A scan must not stall the event loop, must close its HTTP client, and scans must not overlap."""
from __future__ import annotations

import asyncio
import threading
import time

import httpx

from backend import main
from backend.services.ingestion import IngestionResult, SourceEvent

EVENT = SourceEvent(source="gdacs", disaster_type="flood", description="test flood", location=(1.0, 2.0))


class SlowSwitchboard:
    active = 0
    max_active = 0
    created = 0
    closed = 0
    lock = threading.Lock()

    def __init__(self) -> None:
        with self.lock:
            type(self).created += 1

    def ingest(self) -> IngestionResult:
        with self.lock:
            type(self).active += 1
            type(self).max_active = max(type(self).max_active, type(self).active)
        time.sleep(0.4)
        with self.lock:
            type(self).active -= 1
        return IngestionResult(mode="LIVE", events=[EVENT], logs=["GDACS: 1 significant alerts"])

    def close(self) -> None:
        with self.lock:
            type(self).closed += 1


def _setup(monkeypatch) -> None:
    for name in ("active", "max_active", "created", "closed"):
        setattr(SlowSwitchboard, name, 0)
    monkeypatch.setattr(main, "IngestionSwitchboard", SlowSwitchboard)
    monkeypatch.setattr(main.settings, "sentinel_mode", "LIVE")

    async def no_logs(*entries):
        return None

    monkeypatch.setattr(main, "_append_logs", no_logs)


def test_other_endpoints_answer_during_scan(monkeypatch):
    _setup(monkeypatch)

    async def run():
        transport = httpx.ASGITransport(app=main.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            scan = asyncio.create_task(c.get("/live/ingest"))
            await asyncio.sleep(0.05)
            started = time.perf_counter()
            probe = await c.get("/mode")
            probe_s = time.perf_counter() - started
            resp = await scan
            return probe, probe_s, resp

    probe, probe_s, resp = asyncio.run(run())
    assert probe.status_code == 200
    assert probe_s < 0.2
    body = resp.json()
    assert body["mode"] == "LIVE"
    assert body["logs"] == ["GDACS: 1 significant alerts"]
    assert [e["description"] for e in body["events"]] == ["test flood"]


def test_scans_do_not_overlap_and_clients_are_closed(monkeypatch):
    _setup(monkeypatch)

    async def run():
        transport = httpx.ASGITransport(app=main.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            return await asyncio.gather(*(c.get("/live/ingest") for _ in range(4)))

    responses = asyncio.run(run())
    assert all(r.status_code == 200 for r in responses)
    assert SlowSwitchboard.max_active == 1
    assert SlowSwitchboard.created == SlowSwitchboard.closed == 4
