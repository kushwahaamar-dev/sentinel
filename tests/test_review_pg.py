"""Adversarial cases from the independent review of the payout guard, kept as regression tests."""
import pytest
from test_payout_guard import (env, run, FakeTransactor, make_event, payout_rows, ledger_rows,  # noqa: F401
                               call, analyze_body, ingest_for_admin, TOKEN, FAKE_TX)
from backend import main, payout_guard
from backend.services.ingestion import SourceEvent
from backend.policy import compute_event_id, usdc_to_units


def ev(desc="M7.1 earthquake number 1", loc=(35.0, 139.0), src="usgs", typ="Earthquake", raw_id="eq-1"):
    return SourceEvent(source=src, disaster_type=typ, description=desc, location=loc, raw={"id": raw_id}, severity="high")


@pytest.mark.parametrize("variant", [
    dict(desc="M7.1 earthquake number 1."),            # trailing punctuation
    dict(desc="M7.1 earthquake no. 1"),
    dict(desc="M7.1 Earthquake number 1 - updated"),   # feed revision
    dict(loc=(35.0001, 139.0)),                        # 11 m move
    dict(loc=(35.00005, 139.0)),                       # rounds up to .0001
    dict(desc="M7.1 earthquake number 1", raw_id="eq-1-v2"),
    dict(desc="M7.1\u00a0earthquake number 1"),         # nbsp is \s so should be same
    dict(desc="M7.1 earthquake number\u200b 1"),        # zero width space
])
def test_near_duplicate_event_gets_paid_again(variant):
    run(main.process_event_pipeline(ev(), allow_real_tx=True))
    run(main.process_event_pipeline(ev(**variant), allow_real_tx=True))
    assert len(FakeTransactor.sends) == 1, f"double payout for {variant}"


def test_signed_zero_location_is_the_same_place():
    a = compute_event_id("s", "t", "d", (0.00001, 1.0))
    b = compute_event_id("s", "t", "d", (-0.00001, 1.0))
    assert a == b


def test_anonymous_mock_payouts_drain_vault_and_deny_admin(monkeypatch):
    monkeypatch.setattr(main.POLICY, "vault_balance_usdc", 300.0)
    for n in range(3):
        r = call("POST", "/analyze", json=analyze_body(n))
        assert r.status_code == 200
    ingest_for_admin(99)
    call("POST", "/analyze", headers={"X-Admin-Token": TOKEN}, json=analyze_body(99))
    assert FakeTransactor.sends, "admin real payout starved by anonymous mock payouts"


def test_anonymous_same_event_repeated_drains(monkeypatch):
    monkeypatch.setattr(main.POLICY, "vault_balance_usdc", 300.0)
    for _ in range(3):
        call("POST", "/analyze", json=analyze_body(1))
    assert len(run(payout_rows())) == 1


def test_resolve_with_hash_does_not_deduct_vault():
    FakeTransactor.behaviour = "none"
    run(main.process_event_pipeline(make_event(1), allow_real_tx=True))
    eid = run(payout_guard.list_pending())[0]["event_id"]
    before = call("GET", "/status").json()["vault_balance"]
    run(payout_guard.resolve_intent(eid, tx_hash=FAKE_TX))
    after = call("GET", "/status").json()["vault_balance"]
    assert after == before - 100, (before, after)


def test_ledger_commit_failure_after_send_keeps_the_spend(monkeypatch):
    """Money is on chain but the final commit keeps failing: the spend must still count, and an operator can finish it."""
    async def boom(*a, **k):
        raise RuntimeError("disk full")

    with monkeypatch.context() as m:
        m.setattr(payout_guard, "finalize_sent", boom)
        m.setattr(main.asyncio, "sleep", lambda *_: _noop())
        r = run(main.process_event_pipeline(make_event(1), allow_real_tx=True))
    assert r.status == "payout_pending_review" and len(FakeTransactor.sends) == 1
    rows = run(ledger_rows())
    assert [(x.status, x.tx_hash) for x in rows] == [("pending", FAKE_TX)]
    assert run(payout_guard.real_vault_balance_usdc(10_000.0)) == 9900.0
    run(payout_guard.resolve_intent(rows[0].event_id, tx_hash=FAKE_TX))
    assert call("GET", "/status").json()["vault_balance"] == 9900.0


async def _noop():
    return None


def test_resolve_without_hash_on_sent_row_enables_double_pay():
    run(main.process_event_pipeline(make_event(1), allow_real_tx=True))
    eid = run(ledger_rows())[0].event_id
    with pytest.raises(payout_guard.ResolveRefused):
        run(payout_guard.resolve_intent(eid))        # operator forgets the hash
    run(main.process_event_pipeline(make_event(1), allow_real_tx=True))
    assert len(FakeTransactor.sends) == 1
    assert [row.status for row in run(ledger_rows())] == ["sent"]


def test_no_http_route_to_resolve_pending():
    paths = {r.path for r in main.app.routes}
    assert any("resolve" in p for p in paths), sorted(paths)


def test_token_only_in_dotenv_not_seen(monkeypatch, tmp_path):
    monkeypatch.delenv(payout_guard.ADMIN_TOKEN_ENV)
    (tmp_path / ".env").write_text(f"SENTINEL_ADMIN_TOKEN={TOKEN}\n")
    monkeypatch.chdir(tmp_path)
    assert payout_guard.token_matches(TOKEN), "token in .env is ignored by guard"


@pytest.mark.parametrize("tok", ["", " ", TOKEN + " ", TOKEN + "\n"])
def test_odd_tokens_rejected(tok):
    r = call("POST", "/analyze", headers={"X-Admin-Token": tok}, json=analyze_body(1))
    assert r.status_code == 401 and not FakeTransactor.sends


def test_invalid_body_with_wrong_token_is_401_not_422():
    r = call("POST", "/mode/toggle", headers={"X-Admin-Token": "bad"}, json={"nope": 1})
    assert r.status_code == 401


def test_token_with_trailing_whitespace_in_env(monkeypatch):
    monkeypatch.setenv(payout_guard.ADMIN_TOKEN_ENV, TOKEN + "\n")
    r = call("POST", "/policy/update", headers={"X-Admin-Token": TOKEN}, params={"max_payout": 5})
    assert r.status_code == 200


def test_begin_intent_db_error_sends_nothing(monkeypatch):
    async def bad(*a, **k): raise RuntimeError("database is locked")
    monkeypatch.setattr(payout_guard, "begin_intent", bad)
    r = run(main.process_event_pipeline(make_event(1), allow_real_tx=True))
    assert r.status == "failed_transaction" and not FakeTransactor.sends


def test_simulate_admin_mock_mode_with_token_is_mock(monkeypatch):
    monkeypatch.setattr(main, "settings", main.settings.model_copy(update={"sentinel_mode": "MOCK"}))
    run(main.process_event_pipeline(make_event(1), allow_real_tx=True))
    assert not FakeTransactor.sends


def test_amount_conversion_is_exact():
    for cents in range(1, 100000):
        amount = f"{cents / 100:.2f}"
        assert usdc_to_units(amount) == cents * 10_000
