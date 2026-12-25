"""Admin auth and real-payout safety. No network, no chain: PayoutTransactor is faked."""
from __future__ import annotations

import asyncio
import hmac
import logging

import httpx
import pytest
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool
from sqlmodel import SQLModel, select

from backend import agent, database, main, payout_guard
from backend.config import get_settings
from backend.services.ingestion import SourceEvent
from backend.services.onchain import PayoutNotBroadcast, PayoutOutcomeUnknown, PayoutReverted

TOKEN = "correct-horse-battery-staple"
FAKE_TX = "0x" + "a" * 64
MOCK_TX = "0x" + "e" * 64


class FakeTransactor:
    """Stands in for PayoutTransactor. behaviour:
    ok            broadcast returns a hash, receipt is a success
    raise         broadcast raises an unexplained error (outcome unknown)
    none          broadcast returns no hash
    not_broadcast broadcast fails before anything was sent
    reverted      receipt says the transaction failed
    no_receipt    no receipt arrives in time
    """

    sends: list[tuple[str, int]] = []
    behaviour = "ok"

    def __init__(self, **_):
        pass

    def broadcast_payout(self, to_address, amount_units, reason):
        if FakeTransactor.behaviour == "not_broadcast":
            raise PayoutNotBroadcast("rpc down")
        FakeTransactor.sends.append((to_address, amount_units))
        if FakeTransactor.behaviour == "raise":
            raise RuntimeError("rpc exploded")
        if FakeTransactor.behaviour == "none":
            return None
        # the first send of a test returns FAKE_TX; later ones get their own hash, as a chain would
        n = len(FakeTransactor.sends)
        return FAKE_TX if n == 1 else "0x" + format(n, "x").rjust(64, "a")

    def wait_for_receipt(self, tx_hash, timeout=0):
        if FakeTransactor.behaviour == "reverted":
            raise PayoutReverted(tx_hash)
        if FakeTransactor.behaviour == "no_receipt":
            raise PayoutOutcomeUnknown("timed out", tx_hash=tx_hash)


class FakeVerifier:
    """Stands in for onchain.verify_payout_tx. error: None to accept, or an exception to raise."""

    calls: list[dict] = []
    error: Exception | None = None

    @staticmethod
    def verify(tx_hash, **kwargs):
        FakeVerifier.calls.append({"tx_hash": tx_hash, **kwargs})
        if FakeVerifier.error is not None:
            raise FakeVerifier.error


def make_event(n: int = 1) -> SourceEvent:
    return SourceEvent(
        source="usgs",
        disaster_type="Earthquake",
        description=f"M7.1 earthquake number {n}",
        location=(-80.0 + (n * 13) % 160, 139.0),  # distinct events are far apart, so none count as near-matches
        raw={"id": f"eq-{n}"},
        severity="high",
    )


@pytest.fixture(autouse=True)
def env(tmp_path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 't.db'}", poolclass=NullPool)
    monkeypatch.setattr(database, "engine", engine)

    async def create():
        async with engine.begin() as conn:
            await conn.run_sync(SQLModel.metadata.create_all)

    asyncio.run(create())

    monkeypatch.setenv(payout_guard.ADMIN_TOKEN_ENV, TOKEN)
    live = main.settings.model_copy(
        update={
            "sentinel_mode": "LIVE",
            "ledger_persistent": True,
            "sentinel_private_key": "not-a-real-key",
            "rpc_url": "http://rpc.invalid",
            "contract_address": "0x" + "1" * 40,
            "chain_id": 1,
        }
    )
    monkeypatch.setattr(main, "settings", live)
    monkeypatch.setattr(main, "PayoutTransactor", FakeTransactor)
    monkeypatch.setattr(main, "verify_payout_tx", FakeVerifier.verify)
    FakeVerifier.calls = []
    FakeVerifier.error = None
    monkeypatch.setattr(main.POLICY, "vault_balance_usdc", 10_000.0)
    monkeypatch.setattr(main.POLICY, "max_payout_usdc", 100)
    monkeypatch.setattr(
        main,
        "get_ai_decision",
        lambda *a, **k: {
            "authorization": "YES",
            "confidence_score": 95,
            "reasoning": "test",
            "payout_amount_usdc": "100",
        },
    )
    FakeTransactor.sends = []
    FakeTransactor.behaviour = "ok"
    yield


def run(coro):
    return asyncio.run(coro)


async def payout_rows():
    async for session in database.get_session():
        rows = (await session.execute(select(database.SentinelEventDB))).scalars().all()
        return [r for r in rows if r.payout_tx]


async def ledger_rows():
    async for session in database.get_session():
        return (await session.execute(select(payout_guard.PayoutIntent))).scalars().all()


def call(method, path, headers=None, **kw):
    async def go():
        transport = httpx.ASGITransport(app=main.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as c:
            return await c.request(method, path, headers=headers, **kw)

    return run(go())


def analyze_body(n=1):
    ev = make_event(n)
    return {
        "id": f"usgs:eq-{n}",
        "source": ev.source,
        "disaster_type": ev.disaster_type,
        "description": ev.description,
        "location": list(ev.location),
        "raw": ev.raw,
        "severity": ev.severity,
    }


def ingest_for_admin(*numbers):
    """Pretend the server ingested these events itself (real payouts look events up by id)."""
    for n in numbers or (1,):
        main._remember_event(make_event(n))


# ---- auth -----------------------------------------------------------------

@pytest.mark.parametrize("path,kw", [
    ("/policy/update", {"params": {"max_payout": 5}}),
    ("/mode/toggle", {"json": {"mode": "MOCK"}}),
    ("/payouts/pending", {}),
])
def test_protected_routes_reject_missing_and_wrong_token(path, kw):
    method = "GET" if path == "/payouts/pending" else "POST"
    assert call(method, path, **kw).status_code == 401
    assert call(method, path, headers={"X-Admin-Token": "wrong"}, **kw).status_code == 401
    assert main.POLICY.max_payout_usdc == 100


def test_protected_routes_fail_closed_when_token_unset(monkeypatch):
    monkeypatch.delenv(payout_guard.ADMIN_TOKEN_ENV)
    for supplied in (None, "", TOKEN):
        headers = {"X-Admin-Token": supplied} if supplied is not None else None
        r = call("POST", "/policy/update", headers=headers, params={"max_payout": 5})
        assert r.status_code == 503
    assert main.POLICY.max_payout_usdc == 100
    assert not payout_guard.token_matches("")


def test_correct_token_unlocks_policy_update():
    r = call("POST", "/policy/update", headers={"X-Admin-Token": TOKEN}, params={"max_payout": 5})
    assert r.status_code == 200
    assert main.POLICY.max_payout_usdc == 5


def test_mode_toggle_with_token(monkeypatch):
    monkeypatch.setenv("SENTINEL_MODE", "MOCK")
    try:
        r = call("POST", "/mode/toggle", headers={"X-Admin-Token": TOKEN}, json={"mode": "MOCK"})
        assert r.status_code == 200
    finally:
        get_settings.cache_clear()


def test_token_compare_is_constant_time(monkeypatch):
    seen = []
    real = hmac.compare_digest

    def spy(a, b):
        seen.append((a, b))
        return real(a, b)

    monkeypatch.setattr(payout_guard.hmac, "compare_digest", spy)
    assert payout_guard.token_matches(TOKEN)
    assert not payout_guard.token_matches("nope")
    assert len(seen) == 2
    assert payout_guard.token_matches("tökén-ünïcode") is False  # non-ascii must not raise


# ---- public demo path -----------------------------------------------------

def test_analyze_without_token_uses_mock_tx_and_never_sends():
    r = call("POST", "/analyze", json=analyze_body())
    assert r.status_code == 200
    assert r.json()["result"]["ai_decision"]["tx_hash"] == MOCK_TX
    assert FakeTransactor.sends == []
    assert asyncio.run(ledger_rows()) == []


def test_analyze_with_wrong_token_is_rejected_and_sends_nothing():
    r = call("POST", "/analyze", headers={"X-Admin-Token": "wrong"}, json=analyze_body())
    assert r.status_code == 401
    assert FakeTransactor.sends == []


def test_simulate_without_token_never_sends(monkeypatch):
    class Result:
        events = [make_event(1), make_event(2)]
        logs: list = []
        mode = "LIVE"

    class Switch:
        def ingest(self):
            return Result()

        def close(self):
            pass

    monkeypatch.setattr(main, "IngestionSwitchboard", Switch)
    r = call("POST", "/simulate", json={})
    assert r.status_code == 200
    assert FakeTransactor.sends == []


def test_admin_analyze_sends_real_tx_once():
    ingest_for_admin()
    r = call("POST", "/analyze", headers={"X-Admin-Token": TOKEN}, json=analyze_body())
    assert r.json()["result"]["ai_decision"]["tx_hash"] == FAKE_TX
    assert len(FakeTransactor.sends) == 1
    ledger = run(ledger_rows())
    assert [(row.status, row.tx_hash) for row in ledger] == [("sent", FAKE_TX)]


def test_mock_payout_does_not_block_later_real_payout():
    ev = make_event()
    mock = run(main.process_event_pipeline(ev))
    assert mock.ai_decision.tx_hash == MOCK_TX
    real = run(main.process_event_pipeline(ev, allow_real_tx=True))
    assert real.ai_decision.tx_hash == FAKE_TX
    assert len(FakeTransactor.sends) == 1
    assert len(run(payout_rows())) == 2


# ---- replay and concurrency -----------------------------------------------

def test_replayed_event_is_not_paid_twice():
    ev = make_event()
    first = run(main.process_event_pipeline(ev, allow_real_tx=True))
    second = run(main.process_event_pipeline(ev, allow_real_tx=True))
    assert first.status == "completed"
    assert second.status == "duplicate_event"
    assert len(FakeTransactor.sends) == 1
    assert len(run(payout_rows())) == 1


def test_replay_survives_restart_because_ledger_is_in_the_db():
    ev = make_event()
    run(main.process_event_pipeline(ev, allow_real_tx=True))
    main.LIVE_EVENT_CACHE.clear()
    again = run(main.process_event_pipeline(ev, allow_real_tx=True))
    assert again.status == "duplicate_event"
    assert len(FakeTransactor.sends) == 1


def test_concurrent_same_event_pays_once():
    async def go():
        return await asyncio.gather(*(main.process_event_pipeline(make_event(), allow_real_tx=True) for _ in range(6)))

    results = run(go())
    assert sorted(r.status for r in results) == ["completed"] + ["duplicate_event"] * 5
    assert len(FakeTransactor.sends) == 1


def test_concurrent_distinct_events_cannot_overspend(monkeypatch):
    monkeypatch.setattr(main.POLICY, "vault_balance_usdc", 150.0)

    async def go():
        return await asyncio.gather(*(main.process_event_pipeline(make_event(n), allow_real_tx=True) for n in range(8)))

    run(go())
    paid = [float(r.payout_amount) for r in run(payout_rows())]
    assert sum(paid) <= 150.0
    assert sum(paid) == 150.0  # 100 then the remaining 50, nothing after
    assert len(FakeTransactor.sends) == 2


def test_concurrent_mock_calls_cannot_overspend_either(monkeypatch):
    monkeypatch.setattr(main.POLICY, "vault_balance_usdc", 150.0)

    async def go():
        return await asyncio.gather(*(main.process_event_pipeline(make_event(n)) for n in range(8)))

    run(go())
    assert sum(float(r.payout_amount) for r in run(payout_rows())) == 150.0


# ---- crash between send and record ----------------------------------------

def test_send_raises_leaves_pending_intent_and_is_never_retried():
    FakeTransactor.behaviour = "raise"
    ev = make_event()
    first = run(main.process_event_pipeline(ev, allow_real_tx=True))
    assert first.status == "payout_pending_review"
    assert run(payout_rows()) == []

    FakeTransactor.behaviour = "ok"
    again = run(main.process_event_pipeline(ev, allow_real_tx=True))
    assert again.status == "payout_pending_review"
    assert len(FakeTransactor.sends) == 1


def test_send_returning_no_hash_is_also_pending():
    FakeTransactor.behaviour = "none"
    res = run(main.process_event_pipeline(make_event(), allow_real_tx=True))
    assert res.status == "payout_pending_review"
    assert [row.status for row in run(ledger_rows())] == ["pending"]


def test_process_dies_after_send_before_record(monkeypatch):
    class Crash(BaseException):
        pass

    async def die(*a, **k):
        raise Crash()

    ev = make_event()
    with monkeypatch.context() as m:
        m.setattr(payout_guard, "finalize_sent", die)
        with pytest.raises(Crash):
            run(main.process_event_pipeline(ev, allow_real_tx=True))
    assert len(FakeTransactor.sends) == 1
    assert run(payout_rows()) == []

    # "restart": the patched call is gone, the database is what survived
    again = run(main.process_event_pipeline(ev, allow_real_tx=True))
    assert again.status == "payout_pending_review"
    assert len(FakeTransactor.sends) == 1


def test_pending_intent_halts_all_real_payouts_but_not_mock():
    FakeTransactor.behaviour = "raise"
    run(main.process_event_pipeline(make_event(1), allow_real_tx=True))
    FakeTransactor.behaviour = "ok"
    other = run(main.process_event_pipeline(make_event(2), allow_real_tx=True))
    assert other.status == "payout_halted_pending_review"
    mock = run(main.process_event_pipeline(make_event(3)))
    assert mock.ai_decision.tx_hash == MOCK_TX
    assert len(FakeTransactor.sends) == 1


def test_pending_listing_and_operator_resolution():
    FakeTransactor.behaviour = "raise"
    run(main.process_event_pipeline(make_event(), allow_real_tx=True))
    listed = call("GET", "/payouts/pending", headers={"X-Admin-Token": TOKEN}).json()["pending"]
    assert len(listed) == 1 and listed[0]["amount_usdc"] == "100"

    run(payout_guard.resolve_intent(listed[0]["event_id"]))  # chain showed nothing sent
    FakeTransactor.behaviour = "ok"
    res = run(main.process_event_pipeline(make_event(), allow_real_tx=True))
    assert res.status == "completed"


def test_resolve_with_tx_hash_marks_sent_and_blocks_replay():
    FakeTransactor.behaviour = "raise"
    run(main.process_event_pipeline(make_event(), allow_real_tx=True))
    event_id = run(payout_guard.list_pending())[0]["event_id"]
    run(payout_guard.resolve_intent(event_id, tx_hash=FAKE_TX))
    FakeTransactor.behaviour = "ok"
    res = run(main.process_event_pipeline(make_event(), allow_real_tx=True))
    assert res.status == "duplicate_event"


# ---- mode toggle reaches the AI -------------------------------------------

def test_mode_toggle_reaches_ai_agent(monkeypatch, caplog):
    monkeypatch.setenv("SENTINEL_MODE", "MOCK")
    get_settings.cache_clear()
    try:
        with caplog.at_level(logging.INFO, logger="backend.agent"):
            agent.get_ai_decision("earthquake", {}, "0, 0")
        assert "MOCK MODE" in caplog.text
        caplog.clear()
        monkeypatch.setenv("SENTINEL_MODE", "LIVE")
        get_settings.cache_clear()
        with caplog.at_level(logging.INFO, logger="backend.agent"):
            agent.get_ai_decision("earthquake", {}, "0, 0")
        assert "MOCK MODE" not in caplog.text
    finally:
        get_settings.cache_clear()
