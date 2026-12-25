"""Bug-history regression and domain invariant property tests (Hypothesis).

Covers historical bug-fix commits:
- af824ea / 8f0bbe0 / 9e1292a: CORS origin allowlist & Vercel preview regex
- 933440b / 22cc947: Double-slash API URL sanitization
- 3f3b30f (FIXES_APPLIED.md): NGO verification/selection consistency, region routing, vault balance
Plus core parametric treasury & fail-closed AI authorization invariants.
"""
from __future__ import annotations

import math
import string
from typing import List

from hypothesis import given, settings as h_settings, strategies as st

from backend.policy import (
    compute_event_id,
    enforce_decision_policy,
    is_allowed_cors_origin,
    sanitize_api_url,
    trigger_bucket,
)
from backend.services.ngo_manager import NGOManager

_NGO_MGR = NGOManager()
_VERCEL_LABEL = st.text(alphabet=string.ascii_lowercase + string.digits + "-", min_size=1, max_size=24).filter(
    lambda s: not s.startswith("-") and not s.endswith("-")
)


# 1. Bug-history: CORS origin allowlist (commits af824ea, 8f0bbe0, 9e1292a)

@given(sub=_VERCEL_LABEL, trailing=st.booleans())
@h_settings(max_examples=100)
def test_cors_allows_valid_vercel_previews(sub: str, trailing: bool):
    origin = f"https://{sub}.vercel.app" + ("/" if trailing else "")
    assert is_allowed_cors_origin(origin)


@given(sub=_VERCEL_LABEL, suffix=_VERCEL_LABEL)
@h_settings(max_examples=100)
def test_cors_rejects_vercel_suffix_spoofing(sub: str, suffix: str):
    spoofed = f"https://{sub}.vercel.app.{suffix}.com"
    assert not is_allowed_cors_origin(spoofed)
    insecure = f"http://{sub}.vercel.app"
    assert not is_allowed_cors_origin(insecure)


# 2. Bug-history: Double-slash API URL sanitization (commits 933440b, 22cc947)

@given(
    scheme=st.sampled_from(["https://", "http://"]),
    host=_VERCEL_LABEL,
    slashes=st.integers(min_value=0, max_value=6),
    path=st.sampled_from(["status", "simulate", "live/ingest", "ngos/eligible", "statistics"]),
)
@h_settings(max_examples=100)
def test_sanitize_api_url_never_produces_double_slash(scheme: str, host: str, slashes: int, path: str):
    raw = f"{scheme}{host}.onrender.com" + ("/" * slashes)
    clean = sanitize_api_url(raw)
    assert not clean.endswith("/")
    assert sanitize_api_url(clean) == clean  # idempotent
    full_url = f"{clean}/{path}"
    after_scheme = full_url[len(scheme):]
    assert "//" not in after_scheme


# 3. Bug-history: NGO verification, address validation & region routing (3f3b30f)

@given(
    disaster=st.sampled_from(["earthquake", "fire", "volcano", "storm", "hurricane", "flood", "tsunami"]),
    lat=st.floats(min_value=-90.0, max_value=90.0, allow_nan=False, allow_infinity=False),
    lon=st.floats(min_value=-180.0, max_value=180.0, allow_nan=False, allow_infinity=False),
)
@h_settings(max_examples=150)
def test_ngo_selection_always_verified_and_consistent_with_eligible(disaster: str, lat: float, lon: float):
    eligible, selected = _NGO_MGR.get_eligible(disaster, (lat, lon))
    direct = _NGO_MGR.select_recipient(disaster, (lat, lon))
    assert direct == selected
    if selected is not None:
        assert selected.verified
        assert _NGO_MGR.is_verified(selected.address)
        ok, err = _NGO_MGR.validate_address(selected.address)
        assert ok and err is None
        assert any(e["id"] == selected.id for e in eligible)


@given(
    lat=st.floats(min_value=25.0, max_value=50.0, allow_nan=False, allow_infinity=False),
    lon=st.floats(min_value=-100.0, max_value=-70.0, allow_nan=False, allow_infinity=False),
)
@h_settings(max_examples=80)
def test_us_region_is_reachable_and_prefers_regional_ngo(lat: float, lon: float):
    assert _NGO_MGR._get_region(lat, lon) == "us"
    selected = _NGO_MGR.select_recipient("hurricane", (lat, lon))
    assert selected is not None
    assert "us" in selected.regions


@given(ws=st.text(alphabet=" \t\n\r", min_size=0, max_size=10))
def test_empty_disaster_type_never_matches_ngo(ws: str):
    assert _NGO_MGR.select_recipient(ws, (35.67, 139.65)) is None
    eligible, selected = _NGO_MGR.get_eligible(ws, (35.67, 139.65))
    assert eligible == []
    assert selected is None


@given(raw=st.text(min_size=0, max_size=60))
@h_settings(max_examples=150)
def test_validate_address_fail_closed_for_arbitrary_strings(raw: str):
    ok, err = _NGO_MGR.validate_address(raw)
    if ok:
        assert err is None
        assert raw.strip().startswith("0x")
        assert len(raw.strip()) == 42
        assert _NGO_MGR.is_verified(raw.strip())
    else:
        assert err is not None


# 4. Core Smart Treasury & AI Authorization Fail-Closed Invariants

@given(
    auth=st.text(min_size=0, max_size=12),
    confidence=st.one_of(
        st.floats(min_value=-100.0, max_value=200.0),
        st.just(float("nan")),
        st.just(float("inf")),
        st.just("bad"),
    ),
    payout=st.one_of(
        st.floats(min_value=-5000.0, max_value=50000.0),
        st.just(float("nan")),
        st.just(float("inf")),
        st.just("invalid"),
    ),
    max_payout=st.floats(min_value=0.0, max_value=20000.0, allow_nan=False, allow_infinity=False),
    threshold=st.floats(min_value=0.0, max_value=100.0, allow_nan=False, allow_infinity=False),
    vault_balance=st.floats(min_value=0.0, max_value=20000.0, allow_nan=False, allow_infinity=False),
)
@h_settings(max_examples=250)
def test_decision_policy_fail_closed_and_bounded(
    auth, confidence, payout, max_payout, threshold, vault_balance
):
    res = enforce_decision_policy(
        {
            "authorization": auth,
            "decision": "PAYOUT",
            "confidence_score": confidence,
            "payout_amount_usdc": payout,
            "reasoning": "test",
        },
        max_payout_usdc=max_payout,
        confidence_threshold=threshold,
        vault_balance_usdc=vault_balance,
    )

    assert res["authorization"] in ("YES", "NO")
    assert 0.0 <= res["confidence_score"] <= 100.0
    assert math.isfinite(res["confidence_score"])

    amount = float(res["payout_amount_usdc"])
    assert math.isfinite(amount)
    assert amount >= 0.0

    if res["authorization"] == "YES":
        assert res["decision"] == "PAYOUT"
        assert auth.strip().upper() == "YES"
        assert res["confidence_score"] >= threshold
        assert amount > 0.0
        assert amount <= max_payout + 1e-6
        assert amount <= vault_balance + 1e-6
    else:
        assert res["decision"] == "DENY"
        assert res["payout_amount_usdc"] == "0"


@given(
    initial_balance=st.floats(min_value=0.0, max_value=50_000.0, allow_nan=False, allow_infinity=False),
    max_payout=st.floats(min_value=0.0, max_value=10_000.0, allow_nan=False, allow_infinity=False),
    requests=st.lists(
        st.tuples(
            st.sampled_from(["YES", "NO", "MAYBE"]),
            st.floats(min_value=0.0, max_value=100.0, allow_nan=False, allow_infinity=False),
            st.floats(min_value=-100.0, max_value=15_000.0, allow_nan=False, allow_infinity=False),
        ),
        min_size=1,
        max_size=25,
    ),
)
@h_settings(max_examples=120)
def test_treasury_conservation_across_payout_sequence(
    initial_balance: float,
    max_payout: float,
    requests: List[tuple],
):
    balance = initial_balance
    total_disbursed = 0.0
    for auth, conf, req_amt in requests:
        res = enforce_decision_policy(
            {
                "authorization": auth,
                "confidence_score": conf,
                "payout_amount_usdc": req_amt,
            },
            max_payout_usdc=max_payout,
            confidence_threshold=70,
            vault_balance_usdc=balance,
        )
        paid = float(res["payout_amount_usdc"])
        assert paid <= balance + 1e-2
        assert paid <= max_payout + 1e-2
        balance = max(0.0, balance - paid)
        total_disbursed += paid

    assert total_disbursed <= initial_balance + 0.05 * len(requests)


@given(
    source=st.text(min_size=1, max_size=20),
    disaster=st.text(min_size=0, max_size=30),
    desc=st.text(min_size=0, max_size=60),
    lat=st.floats(min_value=-90.0, max_value=90.0, allow_nan=False, allow_infinity=False),
    lon=st.floats(min_value=-180.0, max_value=180.0, allow_nan=False, allow_infinity=False),
)
@h_settings(max_examples=100)
def test_event_bucket_and_id_properties(source: str, disaster: str, desc: str, lat: float, lon: float):
    bucket = trigger_bucket(disaster)
    assert bucket in {"quake", "fire", "storm", "other"}
    assert trigger_bucket(f"  {disaster.upper()}  ") == bucket

    eid1 = compute_event_id(source, disaster, desc, (lat, lon))
    eid2 = compute_event_id(f" {source.upper()} ", f" {disaster.upper()} ", f" {desc.upper()} ", (lat, lon))
    assert len(eid1) == 16
    assert eid1 == eid2
    int(eid1, 16)


# GDACS event codes must land in a real trigger bucket and match NGO types.

class _FakeResponse:
    def __init__(self, text: str):
        self.text = text

    def raise_for_status(self) -> None:
        pass


class _FakeClient:
    def __init__(self, text: str):
        self._text = text

    def get(self, *args, **kwargs):
        return _FakeResponse(self._text)


def test_gdacs_event_codes_map_to_buckets_and_ngos():
    from backend.services.ingestion import IngestionSwitchboard

    items = "".join(
        f"""<item><gdacs:eventtype>{code.upper()}</gdacs:eventtype><gdacs:alertlevel>Red</gdacs:alertlevel>
        <georss:point>10.0 20.0</georss:point><description>d</description></item>"""
        for code in ("tc", "wf", "eq")
    )
    xml = (
        '<rss xmlns:gdacs="http://www.gdacs.org" xmlns:georss="http://www.georss.org/georss">'
        f"<channel>{items}</channel></rss>"
    )
    events, _ = IngestionSwitchboard(client=_FakeClient(xml)).fetch_gdacs()
    buckets = {e.disaster_type: trigger_bucket(e.disaster_type) for e in events}
    assert set(buckets.values()) == {"storm", "fire", "quake"}
    for e in events:
        assert _NGO_MGR.select_recipient(e.disaster_type, e.location) is not None
