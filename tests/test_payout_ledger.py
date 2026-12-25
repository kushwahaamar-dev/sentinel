"""Held events, recovery routes, the database-level reservation, receipts, and storage rules.

Everything is faked: no real RPC, no keys from the repo, no money.
"""
import asyncio
import os
import sqlite3
import subprocess
import sys
import textwrap
import threading
import time
from types import SimpleNamespace

import pytest
from eth_account import Account
from sqlalchemy import create_engine
from sqlmodel import SQLModel
from web3 import Web3
from web3.exceptions import TimeExhausted

from test_payout_guard import (  # noqa: F401
    env, run, FakeTransactor, make_event, payout_rows, ledger_rows, call, analyze_body, ingest_for_admin, TOKEN, FAKE_TX,
)
from backend import database, main, payout_guard
from backend.services import onchain
from backend.services.ingestion import SourceEvent

ADMIN = {"X-Admin-Token": TOKEN}


def event_without_feed_id():
    return SourceEvent(
        source="owm", disaster_type="storm", description="Hurricane warning", location=(25.7, -80.2), raw={}, severity="high"
    )


def ledger_pairs():
    return [(row.event_id, row.status) for row in run(ledger_rows())]


# ---- real payouts only for events the server ingested ----------------------

def test_admin_analyze_unknown_id_is_rejected_and_sends_nothing():
    r = call("POST", "/analyze", headers=ADMIN, json=analyze_body(1))
    assert r.status_code == 404
    assert FakeTransactor.sends == [] and ledger_pairs() == []


def test_admin_analyze_ignores_event_fields_in_the_request():
    ingest_for_admin(1)
    forged = analyze_body(1) | {"description": "something else entirely", "location": [0.0, 0.0], "disaster_type": "fire"}
    r = call("POST", "/analyze", headers=ADMIN, json=forged)
    assert r.status_code == 200
    (row,) = run(payout_rows())
    assert row.description == make_event(1).description and row.lat == make_event(1).location[0]
    assert ledger_pairs() == [("usgs:eq-1", "sent")]


def test_amount_is_converted_without_float_error(monkeypatch):
    monkeypatch.setattr(main, "get_ai_decision", lambda *a, **k: {
        "authorization": "YES", "confidence_score": 95, "reasoning": "t", "payout_amount_usdc": "2.01"})
    run(main.process_event_pipeline(make_event(1), allow_real_tx=True))
    assert FakeTransactor.sends[0][1] == 2_010_000


# ---- held events ------------------------------------------------------------

def test_event_without_feed_id_is_held_until_an_admin_confirms():
    ev = event_without_feed_id()
    first = run(main.process_event_pipeline(ev, allow_real_tx=True))
    assert first.status == "held_for_confirmation" and FakeTransactor.sends == []

    assert call("GET", "/payouts/held").status_code == 401
    held = call("GET", "/payouts/held", headers=ADMIN).json()["held"]
    assert [h["reason"] for h in held] == ["no_stable_feed_id"]

    again = run(main.process_event_pipeline(ev, allow_real_tx=True))
    assert again.status == "held_for_confirmation" and FakeTransactor.sends == []

    assert call("POST", "/payouts/held/confirm", json={"event_key": held[0]["event_key"]}).status_code == 401
    ok = call("POST", "/payouts/held/confirm", headers=ADMIN, json={"event_key": held[0]["event_key"]})
    assert ok.status_code == 200 and FakeTransactor.sends == []  # confirming sends nothing by itself
    assert call("GET", "/payouts/held", headers=ADMIN).json()["held"] == []

    paid = run(main.process_event_pipeline(ev, allow_real_tx=True))
    assert paid.status == "completed" and len(FakeTransactor.sends) == 1
    assert run(main.process_event_pipeline(ev, allow_real_tx=True)).status == "duplicate_event"
    assert len(FakeTransactor.sends) == 1


def test_confirming_an_unknown_event_is_404():
    assert call("POST", "/payouts/held/confirm", headers=ADMIN, json={"event_key": "nope"}).status_code == 404


def test_near_match_is_held_then_payable_after_confirmation():
    first = SourceEvent("usgs", "Earthquake", "M7.1 quake", (35.0, 139.0), {"id": "eq-a"}, "high")
    second = SourceEvent("usgs", "Earthquake", "M7.1 quake revised", (35.2, 139.1), {"id": "eq-b"}, "high")
    run(main.process_event_pipeline(first, allow_real_tx=True))
    held = run(main.process_event_pipeline(second, allow_real_tx=True))
    assert held.status == "held_for_confirmation" and len(FakeTransactor.sends) == 1
    (item,) = run(payout_guard.list_held())
    assert item["matched_event_id"] == "usgs:eq-a"
    run(payout_guard.confirm_hold("usgs:eq-b"))
    assert run(main.process_event_pipeline(second, allow_real_tx=True)).status == "completed"
    assert len(FakeTransactor.sends) == 2


def test_far_away_or_different_kind_is_not_held():
    base = SourceEvent("usgs", "Earthquake", "M7 quake", (35.0, 139.0), {"id": "a"}, "high")
    far = SourceEvent("usgs", "Earthquake", "M7 quake", (-30.0, 20.0), {"id": "b"}, "high")
    other_kind = SourceEvent("eonet", "wildfire", "Fire", (35.0, 139.0), {"id": "c"}, "high")
    for ev in (base, far, other_kind):
        assert run(main.process_event_pipeline(ev, allow_real_tx=True)).status == "completed"
    assert len(FakeTransactor.sends) == 3


# ---- the balance real payouts are gated on ---------------------------------

def test_real_balance_ignores_mock_rows_but_counts_other_spend():
    run(main.process_event_pipeline(make_event(1)))  # mock, shows on the dashboard
    assert call("GET", "/status").json()["vault_balance"] == 9900.0
    assert run(payout_guard.real_vault_balance_usdc(10_000.0)) == 10_000.0

    run(main.process_event_pipeline(make_event(2), allow_real_tx=True))
    assert run(payout_guard.real_vault_balance_usdc(10_000.0)) == 9900.0


def test_legacy_real_event_rows_still_count_against_the_vault():
    async def add():
        async for session in database.get_session():
            session.add(database.SentinelEventDB(
                external_id="old", disaster_type="x", description="old", lat=0, lon=0,
                payout_tx="0x" + "b" * 64, payout_amount="250"))
            await session.commit()

    run(add())
    assert run(payout_guard.real_vault_balance_usdc(1000.0)) == 750.0


# ---- recovery routes --------------------------------------------------------

def make_pending():
    FakeTransactor.behaviour = "raise"
    run(main.process_event_pipeline(make_event(1), allow_real_tx=True))
    FakeTransactor.behaviour = "ok"
    return "usgs:eq-1"


def resolve(**body):
    return call("POST", "/payouts/resolve", headers=ADMIN, json=body)


def test_resolve_routes_need_the_admin_token():
    assert call("POST", "/payouts/resolve", json={"event_id": "x", "outcome": "not_sent"}).status_code == 401
    assert call("POST", "/payouts/resolve", headers={"X-Admin-Token": "bad"}, json={}).status_code == 401


def test_resolve_sent_needs_a_valid_hash_and_records_the_spend():
    event_id = make_pending()
    assert resolve(event_id=event_id, outcome="sent").status_code == 400
    assert resolve(event_id=event_id, outcome="sent", tx_hash="0x123").status_code == 409
    assert resolve(event_id=event_id, outcome="maybe").status_code == 400
    assert resolve(event_id="missing", outcome="not_sent").status_code == 404

    assert resolve(event_id=event_id, outcome="sent", tx_hash=FAKE_TX).status_code == 200
    assert ledger_pairs() == [(event_id, "sent")]
    assert call("GET", "/status").json()["vault_balance"] == 9900.0
    assert call("GET", "/payouts/pending", headers=ADMIN).json()["pending"] == []


def test_resolve_never_touches_a_sent_row():
    run(main.process_event_pipeline(make_event(1), allow_real_tx=True))
    assert resolve(event_id="usgs:eq-1", outcome="not_sent").status_code == 409
    assert resolve(event_id="usgs:eq-1", outcome="sent", tx_hash=FAKE_TX).status_code == 409
    assert ledger_pairs() == [("usgs:eq-1", "sent")]
    assert run(main.process_event_pipeline(make_event(1), allow_real_tx=True)).status == "duplicate_event"
    assert len(FakeTransactor.sends) == 1


def test_resolve_not_sent_frees_the_event_and_the_balance():
    event_id = make_pending()
    assert run(payout_guard.real_vault_balance_usdc(10_000.0)) == 9900.0  # pending counts as spent
    assert resolve(event_id=event_id, outcome="not_sent", confirm_not_broadcast=True).status_code == 200
    assert run(payout_guard.real_vault_balance_usdc(10_000.0)) == 10_000.0
    assert run(main.process_event_pipeline(make_event(1), allow_real_tx=True)).status == "completed"
    assert ledger_pairs() == [(event_id, "failed"), (event_id, "sent")]


def test_resolve_refuses_a_hash_that_differs_from_the_broadcast_one():
    FakeTransactor.behaviour = "no_receipt"
    run(main.process_event_pipeline(make_event(1), allow_real_tx=True))
    (pending,) = call("GET", "/payouts/pending", headers=ADMIN).json()["pending"]
    assert pending["tx_hash"] == FAKE_TX
    assert resolve(event_id=pending["event_id"], outcome="sent", tx_hash="0x" + "c" * 64).status_code == 409


# ---- broadcast and receipt outcomes ----------------------------------------

def test_failure_before_broadcast_is_not_spent_and_can_be_retried():
    FakeTransactor.behaviour = "not_broadcast"
    res = run(main.process_event_pipeline(make_event(1), allow_real_tx=True))
    assert res.status == "failed_transaction"
    assert ledger_pairs() == [("usgs:eq-1", "failed")]
    FakeTransactor.behaviour = "ok"
    assert run(main.process_event_pipeline(make_event(1), allow_real_tx=True)).status == "completed"
    assert run(payout_guard.list_pending()) == []


def test_reverted_transaction_is_not_paid():
    FakeTransactor.behaviour = "reverted"
    res = run(main.process_event_pipeline(make_event(1), allow_real_tx=True))
    assert res.status == "failed_transaction"
    assert run(payout_rows()) == []
    assert run(payout_guard.real_vault_balance_usdc(10_000.0)) == 10_000.0
    assert run(payout_guard.list_pending()) == []


def test_no_receipt_in_time_stays_pending_with_the_hash():
    FakeTransactor.behaviour = "no_receipt"
    res = run(main.process_event_pipeline(make_event(1), allow_real_tx=True))
    assert res.status == "payout_pending_review"
    assert [(r["tx_hash"]) for r in run(payout_guard.list_pending())] == [FAKE_TX]
    assert run(payout_rows()) == []
    assert run(payout_guard.real_vault_balance_usdc(10_000.0)) == 9900.0


# ---- reservation lives in the database -------------------------------------

def reserve(event_key, amount="100", vault=150.0):
    return payout_guard.begin_intent(
        event_key, amount_usdc=amount, amount_units=int(float(amount) * 1_000_000), to_address="0x" + "1" * 40,
        bucket="quake", lat=1.0, lon=1.0,
        event_fields={"external_id": event_key, "disaster_type": "x", "description": "d", "lat": 1.0, "lon": 1.0},
        vault_usdc=vault,
    )


def test_reservation_refuses_what_the_vault_cannot_cover():
    async def go():
        first = await reserve("a")
        await payout_guard.finalize_sent(first, FAKE_TX)
        with pytest.raises(payout_guard.PayoutRefused, match="insufficient_vault"):
            await reserve("b")

    run(go())
    assert [r.event_id for r in run(ledger_rows())] == ["a"]


def test_reservation_refuses_while_another_payout_is_in_flight_and_for_the_same_event():
    async def go():
        await reserve("a", vault=1000.0)
        with pytest.raises(payout_guard.PayoutRefused, match="payout_halted_pending_review"):
            await reserve("b", vault=1000.0)
        with pytest.raises(payout_guard.PayoutRefused, match="payout_pending_review"):
            await reserve("a", vault=1000.0)

    run(go())


_WORKER = textwrap.dedent(
    """
    import asyncio, os, sys, time
    from backend import payout_guard

    async def main():
        while not os.path.exists(sys.argv[2]):
            time.sleep(0.002)
        try:
            await payout_guard.begin_intent(
                sys.argv[1], amount_usdc="100", amount_units=100_000_000, to_address="0x" + "1" * 40,
                bucket="quake", lat=1.0, lon=1.0,
                event_fields={"external_id": sys.argv[1], "disaster_type": "x", "description": "d", "lat": 1.0, "lon": 1.0},
                vault_usdc=100.0,
            )
            print("RESERVED")
        except payout_guard.PayoutRefused as refused:
            print("REFUSED", refused)

    asyncio.run(main())
    """
)


@pytest.mark.parametrize("round_", range(3))
def test_two_processes_cannot_both_reserve_the_last_100(tmp_path, round_):
    db = tmp_path / "shared.db"
    SQLModel.metadata.create_all(create_engine(f"sqlite:///{db}"))
    script = tmp_path / "worker.py"
    script.write_text(_WORKER)
    go = tmp_path / "go"
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env_vars = os.environ | {"SENTINEL_DB_PATH": str(db), "PYTHONPATH": root}
    procs = [
        subprocess.Popen([sys.executable, str(script), name, str(go)], env=env_vars, cwd=root, stdout=subprocess.PIPE, text=True)
        for name in ("one", "two")
    ]
    time.sleep(1.0)  # let both finish importing before the start signal
    go.write_text("go")
    outputs = [p.communicate(timeout=60)[0].strip() for p in procs]
    assert sorted(o.split()[0] for o in outputs) == ["REFUSED", "RESERVED"], outputs
    rows = sqlite3.connect(db).execute("select event_id, status from payoutintent").fetchall()
    assert len(rows) == 1 and rows[0][1] == "pending"


# ---- storage and settings ---------------------------------------------------

def test_real_payouts_are_refused_when_storage_is_not_marked_persistent(monkeypatch):
    monkeypatch.setattr(main, "settings", main.settings.model_copy(update={"ledger_persistent": False}))
    res = run(main.process_event_pipeline(make_event(1), allow_real_tx=True))
    assert res.status == "payout_refused_storage_not_persistent"
    assert FakeTransactor.sends == [] and ledger_pairs() == [] and run(payout_rows()) == []
    # the public demo path is unaffected
    assert run(main.process_event_pipeline(make_event(2))).ai_decision.tx_hash == payout_guard.MOCK_TX


def test_admin_token_is_read_from_dotenv_and_trimmed(monkeypatch, tmp_path):
    monkeypatch.delenv(payout_guard.ADMIN_TOKEN_ENV)
    (tmp_path / ".env").write_text(f"SENTINEL_ADMIN_TOKEN=  {TOKEN}  \n")
    monkeypatch.chdir(tmp_path)
    assert payout_guard.token_matches(TOKEN)
    assert not payout_guard.token_matches(TOKEN + " ")


def test_blank_token_setting_means_disabled(monkeypatch):
    monkeypatch.setenv(payout_guard.ADMIN_TOKEN_ENV, "   ")
    assert call("POST", "/policy/update", headers=ADMIN, params={"max_payout": 5}).status_code == 503


# ---- slow work stays off the event loop ------------------------------------

def test_ai_call_and_send_do_not_block_the_event_loop(monkeypatch):
    def slow_ai(*a, **k):
        time.sleep(0.4)
        return {"authorization": "YES", "confidence_score": 95, "reasoning": "t", "payout_amount_usdc": "100"}

    class SlowTransactor(FakeTransactor):
        def broadcast_payout(self, *a, **k):
            time.sleep(0.4)
            return super().broadcast_payout(*a, **k)

    monkeypatch.setattr(main, "get_ai_decision", slow_ai)
    monkeypatch.setattr(main, "PayoutTransactor", SlowTransactor)

    async def go():
        ticks = 0
        done = asyncio.Event()

        async def ticker():
            nonlocal ticks
            while not done.is_set():
                ticks += 1
                await asyncio.sleep(0.01)

        task = asyncio.create_task(ticker())
        result = await main.process_event_pipeline(make_event(1), allow_real_tx=True)
        done.set()
        await task
        return result, ticks

    result, ticks = run(go())
    assert result.status == "completed"
    assert ticks > 30  # about 80 ticks over 0.8 s if the loop stayed free; a blocked loop gives a handful


def test_payouts_are_still_one_at_a_time(monkeypatch):
    active = {"now": 0, "max": 0}
    guard = threading.Lock()

    class CountingTransactor(FakeTransactor):
        def broadcast_payout(self, *a, **k):
            with guard:
                active["now"] += 1
                active["max"] = max(active["max"], active["now"])
            time.sleep(0.05)
            try:
                return super().broadcast_payout(*a, **k)
            finally:
                with guard:
                    active["now"] -= 1

    monkeypatch.setattr(main, "PayoutTransactor", CountingTransactor)
    monkeypatch.setattr(main.POLICY, "vault_balance_usdc", 10_000.0)

    async def go():
        await asyncio.gather(*(main.process_event_pipeline(make_event(n), allow_real_tx=True) for n in range(1, 6)))

    run(go())
    assert active["max"] == 1 and len(FakeTransactor.sends) == 5


# ---- the real transactor, against a fake web3 -------------------------------

class FakeEth:
    def __init__(self):
        self.sent = []
        self.send_error = None
        self.receipt = {"status": 1}
        self.receipt_error = None
        self.nonce_error = None

    def contract(self, address, abi):
        return FakeContract(address)

    def get_transaction_count(self, address, block="latest"):
        if self.nonce_error:
            raise self.nonce_error
        return 7

    def send_raw_transaction(self, raw):
        if self.send_error:
            raise self.send_error
        self.sent.append(raw)

    def wait_for_transaction_receipt(self, tx_hash, timeout, poll_latency):
        if self.receipt_error:
            raise self.receipt_error
        return self.receipt


class FakeContract:
    def __init__(self, address):
        self.address = address
        self.functions = self

    def disbursePayout(self, to, amount, reason):
        self.call = (to, amount, reason)
        return self

    def build_transaction(self, params):
        return {**params, "to": self.address, "value": 0, "data": b"", "type": 2}


class FakeWeb3:
    to_wei = staticmethod(Web3.to_wei)

    def __init__(self):
        self.eth = FakeEth()


@pytest.fixture
def transactor(monkeypatch):
    key = Account.create().key  # a throwaway key made for this test; nothing is ever funded or sent
    monkeypatch.setattr(onchain, "get_settings", lambda: SimpleNamespace(sentinel_private_key=key.hex()))
    w3 = FakeWeb3()
    return onchain.PayoutTransactor("http://unused.invalid", "0x" + "1" * 40, 1, w3=w3), w3


def test_broadcast_returns_the_hash_of_what_it_sent(transactor):
    t, w3 = transactor
    tx_hash = t.broadcast_payout("0x" + "2" * 40, 5_000_000, "r")
    assert len(w3.eth.sent) == 1 and tx_hash == onchain._hex(Web3.keccak(w3.eth.sent[0]))


def test_failure_before_the_send_is_not_broadcast(transactor):
    t, w3 = transactor
    w3.eth.nonce_error = ConnectionError("rpc down")
    with pytest.raises(onchain.PayoutNotBroadcast):
        t.broadcast_payout("0x" + "2" * 40, 1, "r")
    assert w3.eth.sent == []


def test_failed_send_call_is_unknown_and_carries_the_hash(transactor):
    t, w3 = transactor
    w3.eth.send_error = TimeoutError("read timed out")
    with pytest.raises(onchain.PayoutOutcomeUnknown) as info:
        t.broadcast_payout("0x" + "2" * 40, 1, "r")
    assert info.value.tx_hash and info.value.tx_hash.startswith("0x")


def test_receipt_success_reverted_and_timeout(transactor):
    t, w3 = transactor
    t.wait_for_receipt(FAKE_TX)  # status 1: returns quietly
    w3.eth.receipt = {"status": 0}
    with pytest.raises(onchain.PayoutReverted):
        t.wait_for_receipt(FAKE_TX)
    w3.eth.receipt_error = TimeExhausted("not mined")
    with pytest.raises(onchain.PayoutOutcomeUnknown) as info:
        t.wait_for_receipt(FAKE_TX, timeout=1)
    assert info.value.tx_hash == FAKE_TX
