"""Pure-Python parametric policy, authorization, and event classification logic.

Zero external dependencies so core safety invariants can be verified directly
with unit/property tests and formal models.
"""
from __future__ import annotations

import hashlib
import math
import re
from decimal import Decimal, InvalidOperation
from functools import lru_cache
from typing import Any, Dict, Optional, Tuple

DEFAULT_INITIAL_VAULT_USDC = 10_000.0
DEFAULT_MAX_PAYOUT_USDC = 10_000
DEFAULT_CONFIDENCE_THRESHOLD = 70

_RE_SPACES = re.compile(r"\s+")
_BUCKET_QUAKE_RE = re.compile(r"earthquake|quake|seismic|\beq\b")
_BUCKET_FIRE_RE = re.compile(r"wildfires?|fire|volcano(?:es)?|thermal")
_BUCKET_STORM_RE = re.compile(r"hurricane|cyclone|typhoon|storm|tornado|flood|tsunami|\bfl\b|\bts\b")
VERCEL_ORIGIN_RE = re.compile(r"^https://[a-zA-Z0-9-]+\.vercel\.app/?$")

ALLOWED_CORS_ORIGINS = frozenset({
    "https://sentinel-sigma-five.vercel.app",
    "https://sentinel-sigma-five.vercel.app/",
    "http://localhost:5173",
})


def normalize_text(s: str) -> str:
    return _RE_SPACES.sub(" ", (s or "").strip().casefold())


@lru_cache(maxsize=512)
def trigger_bucket(disaster_type: str) -> str:
    """Map heterogeneous source types to a stable trigger bucket."""
    t = normalize_text(disaster_type)
    if _BUCKET_QUAKE_RE.search(t):
        return "quake"
    if _BUCKET_FIRE_RE.search(t):
        return "fire"
    if _BUCKET_STORM_RE.search(t):
        return "storm"
    return "other"


_GDACS_BUCKETS = {"eq": "quake", "tc": "storm", "wf": "fire", "vo": "fire", "dr": "other"}
_TSUNAMI_RE = re.compile(r"tsunami|\bts\b")


@lru_cache(maxsize=512)
def near_group(disaster_type: str) -> str:
    """Kind of event, for the near-duplicate hold only. Never decides whether an event may be paid.

    GDACS codes (eq, tc, wf, vo, dr) land in the same groups as the EONET and
    NWS names for them, and a tsunami counts with earthquakes, since one
    usually follows the other.
    """
    t = normalize_text(disaster_type)
    if t in _GDACS_BUCKETS:
        return _GDACS_BUCKETS[t]
    if _TSUNAMI_RE.search(t):
        return "quake"
    return trigger_bucket(t)


def compute_event_id(source: str, disaster_type: str, description: str, location: Tuple[float, float]) -> str:
    h = hashlib.sha1()
    h.update(normalize_text(source).encode())
    h.update(normalize_text(disaster_type).encode())
    h.update(normalize_text(description).encode())
    h.update(f"{_coord(location[0])},{_coord(location[1])}".encode())
    return h.hexdigest()[:16]


def _coord(value: float) -> str:
    """Four decimals, with no negative zero ("-0.0000")."""
    return f"{round(value, 4) + 0.0:.4f}"


def feed_event_key(source: str, raw: Dict[str, Any]) -> Optional[str]:
    """Identity from the feed's own event id: "<source>:<id>". None if the feed gave none."""
    feed_id = (raw or {}).get("id")
    if feed_id is None or not str(feed_id).strip():
        return None
    return f"{normalize_text(source)}:{str(feed_id).strip()}"


def distance_km(a: Tuple[float, float], b: Tuple[float, float]) -> float:
    lat1, lon1, lat2, lon2 = map(math.radians, (a[0], a[1], b[0], b[1]))
    h = math.sin((lat2 - lat1) / 2) ** 2 + math.cos(lat1) * math.cos(lat2) * math.sin((lon2 - lon1) / 2) ** 2
    return 6371.0 * 2 * math.asin(min(1.0, math.sqrt(h)))


def usdc_to_units(amount: str) -> int:
    """Whole micro-USDC for a decimal amount string, without float rounding."""
    try:
        value = Decimal(str(amount))
    except InvalidOperation as exc:
        raise ValueError(f"bad amount: {amount!r}") from exc
    if not value.is_finite() or value < 0:
        raise ValueError(f"bad amount: {amount!r}")
    units = value * 1_000_000
    if units != units.to_integral_value():
        raise ValueError(f"amount has more than 6 decimals: {amount!r}")
    return int(units)


def is_allowed_cors_origin(origin: str) -> bool:
    """Check whether an HTTP Origin header is permitted by Sentinel's CORS policy."""
    if origin in ALLOWED_CORS_ORIGINS:
        return True
    return bool(VERCEL_ORIGIN_RE.match(origin))


def sanitize_api_url(url: str) -> str:
    """Strip trailing slashes to prevent double-slash API URLs."""
    return re.sub(r"/+$", "", (url or "").strip())


def enforce_decision_policy(
    raw_decision: Dict[str, Any],
    *,
    max_payout_usdc: float = DEFAULT_MAX_PAYOUT_USDC,
    confidence_threshold: float = DEFAULT_CONFIDENCE_THRESHOLD,
    vault_balance_usdc: float | None = None,
) -> Dict[str, Any]:
    """Fail-closed enforcement of AI decision authorization, confidence, and payout caps.

    Guarantees:
    - authorization is strictly "YES" or "NO" (any other value -> "NO").
    - decision is "PAYOUT" iff authorization == "YES", else "DENY".
    - confidence_score is finite and clamped to [0, 100]; if < confidence_threshold, denied.
    - payout_amount_usdc is finite, >= 0, <= max_payout_usdc, and <= vault_balance_usdc (if given).
    - If denied (or effective payout <= 0), authorization="NO", decision="DENY", payout_amount_usdc="0".
    """
    auth = str(raw_decision.get("authorization", "")).strip().upper()
    try:
        confidence = float(raw_decision.get("confidence_score", 0))
    except (TypeError, ValueError):
        confidence = 0.0
    if not math.isfinite(confidence):
        confidence = 0.0
    confidence = max(0.0, min(100.0, confidence))

    try:
        payout = float(raw_decision.get("payout_amount_usdc", 0))
    except (TypeError, ValueError):
        payout = 0.0
    if not math.isfinite(payout) or payout < 0.0:
        payout = 0.0

    reasoning = str(raw_decision.get("reasoning", "No reasoning provided"))

    cap = max(0.0, float(max_payout_usdc))
    if vault_balance_usdc is not None:
        cap = min(cap, max(0.0, float(vault_balance_usdc)))

    if auth != "YES" or confidence < confidence_threshold or payout <= 0.0 or cap <= 0.0:
        return {
            "authorization": "NO",
            "decision": "DENY",
            "confidence_score": confidence,
            "reasoning": reasoning,
            "payout_amount_usdc": "0",
        }

    bounded_payout = min(payout, cap)
    payout_str = str(int(bounded_payout)) if bounded_payout.is_integer() else f"{bounded_payout:.2f}"
    return {
        "authorization": "YES",
        "decision": "PAYOUT",
        "confidence_score": confidence,
        "reasoning": reasoning,
        "payout_amount_usdc": payout_str,
    }
