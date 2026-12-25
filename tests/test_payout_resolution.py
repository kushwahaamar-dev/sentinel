"""Stricter closing of pending payouts and strict settings. Everything is faked: no RPC, no keys, no money."""
import pytest
from eth_account import Account
from web3 import Web3

from test_payout_guard import (  # noqa: F401
    env, run, FakeTransactor, FakeVerifier, make_event, call, TOKEN, FAKE_TX,
)
from backend import main
from backend.config import Settings
from backend.services import onchain
from backend.services.onchain import PayoutMismatch, verify_payout_tx

ADMIN = {"X-Admin-Token": TOKEN}
CONTRACT = "0x" + "1" * 40
OTHER_CONTRACT = "0x" + "2" * 40


def resolve(**body):
    return call("POST", "/payouts/resolve", headers=ADMIN, json=body)


def pending_without_hash():
    FakeTransactor.behaviour = "raise"
    run(main.process_event_pipeline(make_event(1), allow_real_tx=True))
    FakeTransactor.behaviour = "ok"
    return "usgs:eq-1"


def pending_status():
    return call("GET", "/payouts/pending", headers=ADMIN).json()["pending"]


# ---- not_sent on a row with no hash needs an explicit confirmation -----------

def test_not_sent_without_a_hash_needs_confirmation():
    event_id = pending_without_hash()
    for body in ({}, {"confirm_not_broadcast": False}):
        r = resolve(event_id=event_id, outcome="not_sent", **body)
        assert r.status_code == 409
        assert "no transaction" in r.json()["detail"] and "broadcast" in r.json()["detail"]
    assert len(pending_status()) == 1
    assert resolve(event_id=event_id, outcome="not_sent", confirm_not_broadcast=True).status_code == 200
    assert pending_status() == []


def test_confirmation_does_not_loosen_the_rule_for_rows_with_a_hash():
    FakeTransactor.behaviour = "no_receipt"
    run(main.process_event_pipeline(make_event(1), allow_real_tx=True))  # hash recorded, outcome unknown
    r = resolve(event_id="usgs:eq-1", outcome="not_sent", confirm_not_broadcast=True)
    assert r.status_code == 409 and FAKE_TX in r.json()["detail"]
    assert len(pending_status()) == 1


# ---- sent is checked against the chain --------------------------------------

def test_sent_is_checked_against_this_rows_recipient_and_amount():
    event_id = pending_without_hash()
    (recipient, units), = FakeTransactor.sends
    assert resolve(event_id=event_id, outcome="sent", tx_hash=FAKE_TX).status_code == 200
    (call_,) = FakeVerifier.calls
    assert call_["tx_hash"] == FAKE_TX
    assert call_["to_address"] == recipient and call_["amount_units"] == units == 100_000_000
    assert call_["contract_address"] == CONTRACT and call_["rpc_url"] == "http://rpc.invalid"


@pytest.mark.parametrize("error", [PayoutMismatch("paid a different amount"), TimeoutError("no receipt"), ConnectionError("rpc down")])
def test_sent_is_refused_when_the_chain_does_not_confirm(error):
    event_id = pending_without_hash()
    FakeVerifier.error = error
    assert resolve(event_id=event_id, outcome="sent", tx_hash=FAKE_TX).status_code == 409
    assert len(pending_status()) == 1


def test_sent_is_refused_without_an_rpc(monkeypatch):
    event_id = pending_without_hash()
    monkeypatch.setattr(main, "settings", main.settings.model_copy(update={"rpc_url": None}))
    assert resolve(event_id=event_id, outcome="sent", tx_hash=FAKE_TX).status_code == 409
    assert FakeVerifier.calls == []
    assert len(pending_status()) == 1


# ---- the receipt check itself, with a fake web3 ------------------------------

class FakeEth:
    def __init__(self, contract_factory, receipt, tx):
        self._contract, self.receipt, self.tx = contract_factory, receipt, tx

    def contract(self, **kw):
        return self._contract(**kw)

    def wait_for_transaction_receipt(self, tx_hash, timeout=0, poll_latency=0):
        if self.receipt is None:
            raise TimeoutError("no receipt")
        return self.receipt

    def get_transaction(self, tx_hash):
        return self.tx


class FakeW3:
    def __init__(self, receipt, tx):
        self.eth = FakeEth(Web3().eth.contract, receipt, tx)


RECIPIENT = Account.create().address


def payout_tx(to=RECIPIENT, amount=100_000_000, contract=CONTRACT):
    c = Web3().eth.contract(address=Web3.to_checksum_address(CONTRACT), abi=onchain.UNIVERSAL_SENTINEL_ABI)
    data = c.functions.disbursePayout(to, amount, "Disaster").build_transaction(
        {"from": RECIPIENT, "nonce": 0, "gas": 1, "maxFeePerGas": 1, "maxPriorityFeePerGas": 1, "chainId": 1}
    )["data"]
    return {"to": contract, "input": data}


def verify(w3, to=RECIPIENT, amount=100_000_000):
    verify_payout_tx(FAKE_TX, rpc_url="x", contract_address=CONTRACT, to_address=to, amount_units=amount, timeout=1, w3=w3)


def test_verify_accepts_the_matching_payout():
    verify(FakeW3({"status": 1}, payout_tx()))


@pytest.mark.parametrize(
    "receipt,tx",
    [
        ({"status": 0}, payout_tx()),
        ({"status": 1}, payout_tx(contract=OTHER_CONTRACT)),
        ({"status": 1}, payout_tx(to=Account.create().address)),
        ({"status": 1}, payout_tx(amount=100_000_001)),
        ({"status": 1}, {"to": CONTRACT, "input": "0x"}),
        ({"status": 1}, {"to": None, "input": "0x"}),
    ],
)
def test_verify_refuses_anything_else(receipt, tx):
    with pytest.raises(PayoutMismatch):
        verify(FakeW3(receipt, tx))


def test_verify_fails_when_there_is_no_receipt():
    with pytest.raises(TimeoutError):
        verify(FakeW3(None, payout_tx()))


# ---- near-match settings are validated at startup ----------------------------

@pytest.mark.parametrize("name", ["SENTINEL_NEAR_MATCH_HOURS", "SENTINEL_NEAR_MATCH_KM"])
@pytest.mark.parametrize("value", ["nan", "inf", "-inf", "0", "-5", "abc", "0.0"])
def test_bad_limits_stop_startup_and_name_the_variable(monkeypatch, name, value):
    monkeypatch.setenv(name, value)
    with pytest.raises(ValueError) as caught:
        Settings(_env_file=None)
    assert name in str(caught.value) and repr(value) in str(caught.value)


@pytest.mark.parametrize("name", ["SENTINEL_NEAR_MATCH_HOURS", "SENTINEL_NEAR_MATCH_KM"])
def test_blank_limit_keeps_the_default(monkeypatch, name):
    monkeypatch.setenv(name, "  ")
    s = Settings(_env_file=None)
    assert getattr(s, name.lower().replace("sentinel_", "")) in (100.0, 72.0)
