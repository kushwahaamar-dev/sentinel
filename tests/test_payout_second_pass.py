"""Second hardening pass: resolve with a broadcast hash, unique hashes, near-match inside the reservation,
cross-feed kinds and settings. Everything is faked: no RPC, no keys, no money."""
import os
import sqlite3
import subprocess
import sys
import textwrap
import time

import pytest
from sqlalchemy import create_engine, text
from sqlalchemy.exc import IntegrityError
from sqlmodel import SQLModel

from test_payout_guard import (  # noqa: F401
    env, run, FakeTransactor, make_event, payout_rows, ledger_rows, call, TOKEN, FAKE_TX,
)
from backend import database, main, payout_guard
from backend.config import Settings
from backend.policy import near_group, trigger_bucket
from backend.services.ingestion import SourceEvent

ADMIN = {"X-Admin-Token": TOKEN}
OTHER_TX = "0x" + "b" * 64


def resolve(**body):
    return call("POST", "/payouts/resolve", headers=ADMIN, json=body)


def pending_with_hash(event=1):
    FakeTransactor.behaviour = "no_receipt"
    run(main.process_event_pipeline(make_event(event), allow_real_tx=True))
    FakeTransactor.behaviour = "ok"
    return f"usgs:eq-{event}"


def ledger_pairs():
    return [(row.event_id, row.status) for row in run(ledger_rows())]


# ---- 1. not_sent on a row with a broadcast hash -----------------------------

def test_not_sent_is_refused_while_the_broadcast_may_still_confirm():
    event_id = pending_with_hash()
    FakeTransactor.behaviour = "no_receipt"  # the chain does not answer
    r = resolve(event_id=event_id, outcome="not_sent")
    assert r.status_code == 409
    assert ledger_pairs() == [(event_id, "pending")]
    assert run(main.process_event_pipeline(make_event(1), allow_real_tx=True)).status == "payout_pending_review"
    assert len(FakeTransactor.sends) == 1


def test_not_sent_is_refused_when_the_transaction_actually_succeeded():
    event_id = pending_with_hash()
    FakeTransactor.behaviour = "ok"  # receipt says success
    r = resolve(event_id=event_id, outcome="not_sent")
    assert r.status_code == 409 and "sent" in r.json()["detail"]
    assert ledger_pairs() == [(event_id, "pending")]


def test_not_sent_is_refused_when_the_chain_cannot_be_asked(monkeypatch):
    event_id = pending_with_hash()

    def broken(**_):
        raise RuntimeError("rpc down")

    monkeypatch.setattr(main, "PayoutTransactor", broken)
    assert resolve(event_id=event_id, outcome="not_sent").status_code == 409
    assert ledger_pairs() == [(event_id, "pending")]


def test_not_sent_is_allowed_once_the_transaction_is_shown_reverted():
    event_id = pending_with_hash()
    FakeTransactor.behaviour = "reverted"
    assert resolve(event_id=event_id, outcome="not_sent").status_code == 200
    assert ledger_pairs() == [(event_id, "failed")]
    FakeTransactor.behaviour = "ok"
    assert run(main.process_event_pipeline(make_event(1), allow_real_tx=True)).status == "completed"


def test_receipt_check_is_bounded(monkeypatch):
    event_id = pending_with_hash()
    seen = []
    original = FakeTransactor.wait_for_receipt

    def spy(self, tx_hash, timeout=0):
        seen.append(timeout)
        return original(self, tx_hash, timeout)

    monkeypatch.setattr(FakeTransactor, "wait_for_receipt", spy)
    FakeTransactor.behaviour = "reverted"
    resolve(event_id=event_id, outcome="not_sent")
    assert seen == [main.RESOLVE_RECEIPT_WAIT_SECONDS] and 0 < seen[0] <= 30


def test_python_level_resolve_also_refuses_without_proof():
    event_id = pending_with_hash()
    with pytest.raises(payout_guard.ResolveRefused):
        run(payout_guard.resolve_intent(event_id))
    with pytest.raises(payout_guard.ResolveRefused):
        run(payout_guard.resolve_intent(event_id, reverted_hash=OTHER_TX))  # proof for some other transaction
    assert ledger_pairs() == [(event_id, "pending")]


def test_not_sent_without_a_hash_still_works():
    FakeTransactor.behaviour = "raise"
    run(main.process_event_pipeline(make_event(1), allow_real_tx=True))
    assert resolve(event_id="usgs:eq-1", outcome="not_sent", confirm_not_broadcast=True).status_code == 200


# ---- 2. a hash can sit on only one payout -----------------------------------

def test_resolve_sent_refuses_a_hash_used_on_another_row():
    run(main.process_event_pipeline(make_event(1), allow_real_tx=True))  # sent with FAKE_TX
    FakeTransactor.behaviour = "raise"
    run(main.process_event_pipeline(make_event(2), allow_real_tx=True))  # pending, no hash
    r = resolve(event_id="usgs:eq-2", outcome="sent", tx_hash=FAKE_TX)
    assert r.status_code == 409 and "already recorded" in r.json()["detail"]
    r = resolve(event_id="usgs:eq-2", outcome="sent", tx_hash=FAKE_TX.upper().replace("0X", "0x"))
    assert r.status_code == 409  # case does not make it a different hash
    assert ledger_pairs() == [("usgs:eq-1", "sent"), ("usgs:eq-2", "pending")]
    assert len(run(payout_rows())) == 1


def test_database_refuses_two_rows_with_the_same_hash():
    async def go():
        async for session in database.get_session():
            for event in ("a", "b"):
                await session.execute(
                    text(
                        "INSERT INTO payoutintent (event_id, status, amount_usdc, amount_units, to_address, tx_hash, bucket, lat, lon, event_json, created_at, updated_at)"
                        " VALUES (:e, 'failed', '1', 1, 'x', :h, '', 0, 0, '{}', '2026-01-01', '2026-01-01')"
                    ),
                    {"e": event, "h": FAKE_TX},
                )
                if event == "a":
                    await session.commit()
            await session.commit()

    with pytest.raises(IntegrityError):
        run(go())


def test_database_allows_many_rows_without_a_hash():
    run(main.process_event_pipeline(make_event(1), allow_real_tx=True))
    FakeTransactor.behaviour = "not_broadcast"
    for n in (2, 3):
        run(main.process_event_pipeline(make_event(n), allow_real_tx=True))
    assert [r.tx_hash is None for r in run(ledger_rows())] == [False, True, True]


def test_recording_a_broadcast_hash_used_elsewhere_gives_a_clear_error():
    run(main.process_event_pipeline(make_event(1), allow_real_tx=True))  # FAKE_TX is on a sent row
    FakeTransactor.behaviour = "none"
    run(main.process_event_pipeline(make_event(2), allow_real_tx=True))  # pending, no hash
    intent_id = [r.id for r in run(ledger_rows()) if r.event_id == "usgs:eq-2"][0]
    with pytest.raises(payout_guard.ResolveRefused, match="already recorded on another payout"):
        run(payout_guard.record_broadcast(intent_id, FAKE_TX))


def test_a_repeated_chain_hash_never_becomes_a_second_sent_row():
    class SameHash(FakeTransactor):
        def broadcast_payout(self, to_address, amount_units, reason):
            FakeTransactor.sends.append((to_address, amount_units))
            return FAKE_TX

    main.PayoutTransactor = SameHash
    try:
        assert run(main.process_event_pipeline(make_event(1), allow_real_tx=True)).status == "completed"
        res = run(main.process_event_pipeline(make_event(2), allow_real_tx=True))
    finally:
        main.PayoutTransactor = FakeTransactor
    assert res.status == "payout_pending_review"
    assert ledger_pairs() == [("usgs:eq-1", "sent"), ("usgs:eq-2", "pending")]
    assert len(run(payout_rows())) == 1


# ---- 3. near-match inside the reservation, two real processes ---------------

_WORKER = textwrap.dedent(
    """
    import asyncio, os, sys, time
    from backend import payout_guard

    async def main():
        name, lat, wait_for, signal = sys.argv[1], float(sys.argv[2]), sys.argv[3], sys.argv[4]
        while not os.path.exists(wait_for):
            time.sleep(0.002)
        try:
            intent = await payout_guard.begin_intent(
                name, amount_usdc="10", amount_units=10_000_000, to_address="0x" + "1" * 40,
                bucket="quake", lat=lat, lon=139.0, disaster_type="Earthquake", description="d",
                event_fields={"external_id": name, "disaster_type": "Earthquake", "description": "d", "lat": lat, "lon": 139.0},
                vault_usdc=10_000.0,
            )
            await payout_guard.finalize_sent(intent, "0x" + name.encode().hex().rjust(64, "0"))
            print("PAID")
        except payout_guard.PayoutRefused as refused:
            print("REFUSED", refused)
        open(signal, "w").write("done")

    asyncio.run(main())
    """
)


@pytest.mark.parametrize("round_", range(3))
def test_second_process_is_held_by_a_payout_the_first_one_finished(tmp_path, round_):
    """B's early checks would have passed (nothing paid yet); by the time B reserves, A has paid a near-duplicate."""
    db = tmp_path / "shared.db"
    SQLModel.metadata.create_all(create_engine(f"sqlite:///{db}"))
    script = tmp_path / "worker.py"
    script.write_text(_WORKER)
    go, a_done, b_done = tmp_path / "go", tmp_path / "a_done", tmp_path / "b_done"
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env_vars = os.environ | {"SENTINEL_DB_PATH": str(db), "PYTHONPATH": root}

    def start(name, lat, wait_for, signal):
        return subprocess.Popen(
            [sys.executable, str(script), name, lat, str(wait_for), str(signal)], env=env_vars, cwd=root, stdout=subprocess.PIPE, text=True
        )

    proc_a = start("usgs:a", "35.0", go, a_done)
    proc_b = start("usgs:b", "35.2", a_done, b_done)  # about 22 km from A
    time.sleep(1.0)
    go.write_text("go")
    out_a, out_b = proc_a.communicate(timeout=60)[0].strip(), proc_b.communicate(timeout=60)[0].strip()
    assert out_a == "PAID" and out_b == "REFUSED held_for_confirmation", (out_a, out_b)
    conn = sqlite3.connect(db)
    assert conn.execute("select event_id from payoutintent").fetchall() == [("usgs:a",)]
    assert conn.execute("select event_key, matched_event_id from payouthold where status = 'held'").fetchall() == [("usgs:b", "usgs:a")]


@pytest.mark.parametrize("round_", range(4))
def test_two_processes_starting_together_cannot_both_pay_near_duplicates(tmp_path, round_):
    """Both reserve at the same moment: whichever gets the write lock second is refused (held, or halted behind the first)."""
    db = tmp_path / "shared.db"
    SQLModel.metadata.create_all(create_engine(f"sqlite:///{db}"))
    script = tmp_path / "worker.py"
    script.write_text(_WORKER)
    go = tmp_path / "go"
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    env_vars = os.environ | {"SENTINEL_DB_PATH": str(db), "PYTHONPATH": root}
    procs = [
        subprocess.Popen(
            [sys.executable, str(script), name, lat, str(go), str(tmp_path / f"{name[-1]}_done")],
            env=env_vars, cwd=root, stdout=subprocess.PIPE, text=True,
        )
        for name, lat in (("usgs:a", "35.0"), ("usgs:b", "35.2"))
    ]
    time.sleep(1.0)
    go.write_text("go")
    outputs = [p.communicate(timeout=60)[0].strip() for p in procs]
    assert sorted(o.split()[0] for o in outputs) == ["PAID", "REFUSED"], outputs
    assert len(sqlite3.connect(db).execute("select 1 from payoutintent").fetchall()) == 1


def reserve_near(key, lat=35.0, bucket="quake", vault=10_000.0):
    return payout_guard.begin_intent(
        key, amount_usdc="10", amount_units=10_000_000, to_address="0x" + "1" * 40, bucket=bucket, lat=lat, lon=139.0,
        disaster_type="Earthquake", description="d",
        event_fields={"external_id": key, "disaster_type": "Earthquake", "description": "d", "lat": lat, "lon": 139.0},
        vault_usdc=vault,
    )


def test_reservation_itself_holds_a_near_match_and_a_confirmed_hold_passes():
    async def go():
        first = await reserve_near("a")
        await payout_guard.finalize_sent(first, FAKE_TX)
        with pytest.raises(payout_guard.PayoutRefused, match="held_for_confirmation"):
            await reserve_near("b", lat=35.1)
        await payout_guard.confirm_hold("b")
        await reserve_near("b", lat=35.1)

    run(go())
    assert [(r.event_id, r.status) for r in run(ledger_rows())] == [("a", "sent"), ("b", "pending")]


# ---- 4. kinds compare across feeds; limits are settings ---------------------

@pytest.mark.parametrize("a,b", [
    ("Earthquake", "eq"), ("eq", "Seismic"), ("earthquake", "tsunami"), ("eq", "ts"), ("tsunami", "Tsunami warning"),
    ("tc", "Hurricane"), ("tc", "storm"), ("tc", "Tropical cyclone"), ("wf", "wildfires"), ("wf", "wildfire"),
    ("vo", "volcanoes"), ("vo", "Volcano"), ("dr", "drought"),
])
def test_kinds_group_the_same_across_feeds(a, b):
    assert near_group(a) == near_group(b)


@pytest.mark.parametrize("a,b", [("eq", "tc"), ("wf", "tc"), ("earthquake", "wildfire"), ("vo", "dr")])
def test_different_kinds_stay_apart(a, b):
    assert near_group(a) != near_group(b)


def test_grouping_does_not_change_what_can_be_paid():
    assert trigger_bucket("tsunami") == "storm" and trigger_bucket("tc") == "other" and trigger_bucket("eq") == "quake"


def test_quake_then_tsunami_nearby_is_held():
    quake = SourceEvent("usgs", "Earthquake", "M8 quake", (35.0, 139.0), {"id": "q"}, "high")
    wave = SourceEvent("gdacs", "ts", "Tsunami", (35.3, 139.0), {"id": "ts-1"}, "high")
    assert run(main.process_event_pipeline(quake, allow_real_tx=True)).status == "completed"
    assert run(main.process_event_pipeline(wave, allow_real_tx=True)).status == "held_for_confirmation"
    assert len(FakeTransactor.sends) == 1


def test_gdacs_and_eonet_wildfire_nearby_is_held():
    first = SourceEvent("eonet", "wildfires", "Fire", (35.0, 139.0), {"id": "f"}, "high")
    second = SourceEvent("gdacs", "wf", "Fire", (35.2, 139.0), {"id": "wf-1"}, "high")
    run(main.process_event_pipeline(first, allow_real_tx=True))
    assert run(main.process_event_pipeline(second, allow_real_tx=True)).status == "held_for_confirmation"


def pair(km_apart):
    first = SourceEvent("usgs", "Earthquake", "M7 quake", (35.0, 139.0), {"id": "a"}, "high")
    second = SourceEvent("usgs", "Earthquake", "M7 quake", (35.0 + km_apart / 111.2, 139.0), {"id": "b"}, "high")
    run(main.process_event_pipeline(first, allow_real_tx=True))
    return run(main.process_event_pipeline(second, allow_real_tx=True)).status


def test_default_limit_is_100_km():
    assert pair(90) == "held_for_confirmation"


def test_default_limit_lets_a_farther_event_through():
    assert pair(110) == "completed"


def test_distance_limit_is_a_setting(monkeypatch):
    monkeypatch.setenv("SENTINEL_NEAR_MATCH_KM", "300")
    assert pair(250) == "held_for_confirmation"


def test_smaller_distance_limit_lets_a_close_event_through(monkeypatch):
    monkeypatch.setenv("SENTINEL_NEAR_MATCH_KM", "10")
    assert pair(50) == "completed"


def age_ledger(hours):
    async def go():
        async for session in database.get_session():
            await session.execute(text("UPDATE payoutintent SET created_at = datetime(created_at, :shift)"), {"shift": f"-{hours} hours"})
            await session.commit()

    run(go())


def second_nearby_status():
    second = SourceEvent("usgs", "Earthquake", "M7 quake", (35.1, 139.0), {"id": "b"}, "high")
    return run(main.process_event_pipeline(second, allow_real_tx=True)).status


def first_paid():
    run(main.process_event_pipeline(SourceEvent("usgs", "Earthquake", "M7 quake", (35.0, 139.0), {"id": "a"}, "high"), allow_real_tx=True))


def test_default_window_is_72_hours():
    first_paid()
    age_ledger(71)
    assert second_nearby_status() == "held_for_confirmation"


def test_event_after_72_hours_is_a_new_event():
    first_paid()
    age_ledger(73)
    assert second_nearby_status() == "completed"


def test_window_is_a_setting(monkeypatch):
    monkeypatch.setenv("SENTINEL_NEAR_MATCH_HOURS", "6")
    first_paid()
    age_ledger(7)
    assert second_nearby_status() == "completed"


def test_longer_window_is_a_setting(monkeypatch):
    monkeypatch.setenv("SENTINEL_NEAR_MATCH_HOURS", "200")
    first_paid()
    age_ledger(150)
    assert second_nearby_status() == "held_for_confirmation"


def test_limit_defaults_and_blank_values(monkeypatch):
    for name in ("SENTINEL_NEAR_MATCH_KM", "SENTINEL_NEAR_MATCH_HOURS"):
        monkeypatch.delenv(name, raising=False)
    s = Settings(_env_file=None)
    assert (s.near_match_km, s.near_match_hours) == (100.0, 72.0)
    monkeypatch.setenv("SENTINEL_NEAR_MATCH_KM", "  ")
    monkeypatch.setenv("SENTINEL_NEAR_MATCH_HOURS", "")
    s = Settings(_env_file=None)
    assert (s.near_match_km, s.near_match_hours) == (100.0, 72.0)
    monkeypatch.setenv("SENTINEL_NEAR_MATCH_KM", " 25.5 ")
    assert Settings(_env_file=None).near_match_km == 25.5


# ---- 5. the persistent flag never stops startup -----------------------------

@pytest.mark.parametrize("raw,expected", [
    ("", False), ("   ", False), (" True ", True), ("TRUE", True), ("true\n", True), (" 1 ", True), ("yes", True),
    ("false", False), (" False ", False), ("0", False), ("maybe", False), ("nope", False),
])
def test_persistent_flag_values(monkeypatch, raw, expected):
    monkeypatch.setenv("SENTINEL_LEDGER_PERSISTENT", raw)
    assert Settings(_env_file=None).ledger_persistent is expected


def test_persistent_flag_unset_is_false(monkeypatch):
    monkeypatch.delenv("SENTINEL_LEDGER_PERSISTENT", raising=False)
    assert Settings(_env_file=None).ledger_persistent is False


def test_app_imports_with_a_blank_flag():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    for value in ("", "  ", " True "):
        env_vars = os.environ | {"SENTINEL_LEDGER_PERSISTENT": value, "PYTHONPATH": root}
        done = subprocess.run(
            [sys.executable, "-c", "import backend.main"], env=env_vars, cwd=root, capture_output=True, text=True, timeout=120
        )
        assert done.returncode == 0, done.stderr[-500:]
