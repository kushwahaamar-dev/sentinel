import asyncio
from collections import Counter
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import logging
import os
from typing import List, Optional, Tuple

from fastapi import Depends, FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from sqlmodel import desc, func, select

from backend.agent import get_ai_decision
from backend.config import get_settings
from backend import payout_guard
from backend.database import SentinelEventDB, SentinelLog, get_session, init_db
from backend.policy import (
    DEFAULT_INITIAL_VAULT_USDC,
    compute_event_id,
    enforce_decision_policy,
    normalize_text,
    trigger_bucket,
)
from backend.services.ingestion import IngestionSwitchboard, SourceEvent
from backend.services.ngo_manager import NGOManager
from backend.services.onchain import PayoutTransactor

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

settings = get_settings()
ngo_manager = NGOManager()

LIVE_EVENT_CACHE: dict[str, dict] = {}
SOURCE_STATUS_CACHE: dict[str, dict] = {
    "gdacs": {"status": "unknown", "last_check": None, "events": 0},
    "eonet": {"status": "unknown", "last_check": None, "events": 0},
    "nws": {"status": "unknown", "last_check": None, "events": 0},
}
STARTUP_TIME = datetime.now(timezone.utc)


async def _append_logs(*entries: Tuple[str, str]) -> None:
    async for session in get_session():
        for text, status in entries:
            session.add(SentinelLog(text=text, status=status))
        await session.commit()


async def _get_payout_summary(session, include_disaster_type: bool = False):
    payouts_result = await session.execute(
        select(SentinelEventDB).where(SentinelEventDB.payout_tx.isnot(None))
    )
    payouts = payouts_result.scalars().all()
    spent = sum(float(p.payout_amount or 0) for p in payouts)
    last_payout_info = None
    if payouts:
        last = max(payouts, key=lambda p: p.payout_timestamp or p.timestamp)
        last_payout_info = {
            "timestamp": (last.payout_timestamp or last.timestamp).isoformat(),
            "amount": last.payout_amount,
            "ngo_name": last.ngo_name,
            "ngo_address": last.ngo_address,
        }
        if include_disaster_type:
            last_payout_info["disaster_type"] = last.disaster_type
    return payouts, spent, last_payout_info


@asynccontextmanager
async def lifespan(app: FastAPI):
    logger.info("Universal Sentinel Backend Initialized")
    await init_db()
    asyncio.create_task(background_poller())
    yield
    logger.info("Universal Sentinel Backend Shutdown")


async def background_poller():
    """Background task to poll data sources in LIVE mode."""
    while True:
        try:
            if settings.sentinel_mode != "LIVE":
                await asyncio.sleep(60)
                continue

            logger.info("Running background poll...")
            result = IngestionSwitchboard().ingest()

            now = datetime.now(timezone.utc).isoformat()
            source_counts = Counter(e.source for e in result.events)
            for log_text in result.logs:
                log_lower = log_text.lower()
                for src in ("gdacs", "eonet", "nws"):
                    if src in log_lower:
                        SOURCE_STATUS_CACHE[src] = {
                            "status": "ok" if "signal lost" not in log_lower else "error",
                            "last_check": now,
                            "message": log_text,
                            "events": source_counts.get(src, 0),
                        }
                        break

            async for session in get_session():
                five_min_ago = datetime.now(timezone.utc) - timedelta(minutes=5)
                for log_text in result.logs:
                    if any(x in log_text.lower() for x in ("gdacs", "eonet", "nws", "signal lost", "quiet", "no warnings", "alerts")):
                        recent = await session.execute(
                            select(SentinelLog)
                            .where(SentinelLog.text == log_text, SentinelLog.timestamp >= five_min_ago)
                            .limit(1)
                        )
                        if not recent.scalars().first():
                            session.add(SentinelLog(text=log_text, status="ok"))

                for event in result.events:
                    eid = _event_id(event)
                    LIVE_EVENT_CACHE[eid] = _event_out(event, eid)
                await session.commit()

        except Exception as e:
            logger.error(f"Background poll failed: {e}")

        await asyncio.sleep(60)


app = FastAPI(title="Universal Sentinel API", lifespan=lifespan)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "https://sentinel-sigma-five.vercel.app",
        "https://sentinel-sigma-five.vercel.app/",
        "http://localhost:5173",
    ],
    allow_origin_regex=r"^https://[a-zA-Z0-9-]+\.vercel\.app/?$",
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["*"],
)


class SimulationRequest(BaseModel):
    scenario_type: Optional[str] = None


class DecisionResponse(BaseModel):
    authorization: str  # "YES" or "NO"
    decision: str
    confidence_score: float
    reasoning: str
    payout_amount_usdc: str
    tx_hash: Optional[str] = None


class ProcessingResult(BaseModel):
    event: SourceEvent
    ai_decision: DecisionResponse
    status: str


class PolicyConfig(BaseModel):
    """Parametric policy configuration visible to users."""
    max_payout_usdc: int = 10000
    vault_balance_usdc: float = DEFAULT_INITIAL_VAULT_USDC
    triggers: dict = {
        "earthquake": {"min_magnitude": 6.5, "population_threshold": 50000},
        "fire": {"persistence_hours": 24, "thermal_anomaly": True},
        "storm": {"min_category": 3, "evacuation_order": True},
    }
    high_risk_zones: List[str] = ["Miami", "Tokyo", "Manila", "Houston", "New Orleans", "Tampa"]
    ai_confidence_threshold: int = 70


POLICY = PolicyConfig()


@app.get("/status")
async def get_status():
    async for session in get_session():
        logs_res = await session.execute(select(SentinelLog).order_by(desc(SentinelLog.timestamp)).limit(50))
        logs = logs_res.scalars().all()
        _, spent, last_payout_info = await _get_payout_summary(session)

        return {
            "mode": settings.sentinel_mode,
            "processing": False,
            "logs": [{"text": l.text, "status": l.status} for l in reversed(logs)],
            "vault_balance": max(0.0, POLICY.vault_balance_usdc - spent),
            "last_payout": last_payout_info,
        }


async def process_event_pipeline(event: SourceEvent, allow_real_tx: bool = False):
    """Run the full pipeline: Observer -> Judge -> Policy Guard -> Vault.

    Real transactions are only sent when allow_real_tx is set (admin callers).
    One lock covers the vault balance read through the recorded payout, so
    concurrent events cannot both pass the balance check.
    """
    async with payout_guard.payout_lock():
        return await _run_pipeline(event, allow_real_tx)


def _real_tx_possible(allow_real_tx: bool) -> bool:
    return bool(
        allow_real_tx
        and settings.sentinel_mode != "MOCK"
        and settings.sentinel_private_key
        and settings.rpc_url
        and settings.contract_address
        and settings.chain_id is not None
    )


async def _run_pipeline(event: SourceEvent, allow_real_tx: bool):
    logger.info(f"Processing event: {event.description}")
    await _append_logs((f"STEP 1: DISASTER DETECTED - {event.description}", "warn"))

    if _real_tx_possible(allow_real_tx):
        blocked = await payout_guard.payout_block_reason(_event_id(event))
        if blocked:
            await _append_logs((f"STEP 2: PAYOUT WITHHELD ({blocked}) - see payout ledger", "fail"))
            held = DecisionResponse(
                authorization="NO",
                decision="DENY",
                confidence_score=0,
                reasoning=f"Payout withheld: {blocked}",
                payout_amount_usdc="0",
            )
            return ProcessingResult(event=event, ai_decision=held, status=blocked)

    # Compute remaining vault balance before authorizing payout
    vault_balance = POLICY.vault_balance_usdc
    async for session in get_session():
        _, spent, _ = await _get_payout_summary(session)
        vault_balance = max(0.0, POLICY.vault_balance_usdc - spent)

    raw_decision = get_ai_decision(event.disaster_type, event.raw, f"{event.location[0]}, {event.location[1]}")
    enforced = enforce_decision_policy(
        raw_decision,
        max_payout_usdc=POLICY.max_payout_usdc,
        confidence_threshold=POLICY.ai_confidence_threshold,
        vault_balance_usdc=vault_balance,
    )
    decision = DecisionResponse(**enforced)
    authorization = decision.authorization

    await _append_logs(
        (
            f"STEP 2: AI AUTHORIZATION = {authorization} | Decision: {decision.decision} ({decision.confidence_score}% Confidence)",
            "ok" if authorization == "YES" else "fail",
        ),
        (f"AI REASONING: {decision.reasoning}", "ok"),
    )

    if authorization != "YES" or decision.decision != "PAYOUT":
        await _append_logs(
            (f"STEP 3: AUTHORIZATION DENIED - No payout (Authorization: {authorization})", "fail")
        )
        return ProcessingResult(event=event, ai_decision=decision, status="completed")

    ngo_selected = ngo_manager.select_recipient(
        disaster_type=event.disaster_type,
        location=event.location,
        severity=event.severity,
    )
    if not ngo_selected:
        await _append_logs(
            ("STEP 3: NGO SELECTION FAILED - No verified NGO found for this disaster", "fail")
        )
        logger.error("No verified NGO found for disaster type: %s", event.disaster_type)
        return ProcessingResult(event=event, ai_decision=decision, status="failed_no_ngo")

    is_valid, error_msg = ngo_manager.validate_address(ngo_selected.address)
    if not is_valid:
        await _append_logs((f"STEP 3: ADDRESS VALIDATION FAILED - {error_msg}", "fail"))
        logger.error(f"Address validation failed: {error_msg}")
        return ProcessingResult(event=event, ai_decision=decision, status="failed_validation")

    await _append_logs(
        (f"STEP 3: NGO SELECTED - {ngo_selected.name}", "ok"),
        (f"NGO ADDRESS: {ngo_selected.address}", "ok"),
    )

    try:
        await _append_logs(("STEP 4: INITIATING BLOCKCHAIN TRANSACTION...", "warn"))

        if settings.sentinel_mode == "MOCK":
            tx_hash = "0x" + "e" * 64
            await _append_logs(("MOCK MODE: Transaction hash generated (not sent to blockchain)", "warn"))
        else:
            try:
                blockchain_configured = (
                    settings.sentinel_private_key
                    and settings.rpc_url
                    and settings.contract_address
                    and settings.chain_id is not None
                )
                if not allow_real_tx:
                    tx_hash = "0x" + "e" * 64
                    await _append_logs(("LIVE MODE: no admin token on this request, using mock transaction", "warn"))
                elif not blockchain_configured:
                    tx_hash = "0x" + "e" * 64
                    await _append_logs((
                        "LIVE MODE: Blockchain not fully configured (missing RPC_URL, CONTRACT_ADDRESS, or CHAIN_ID), using mock transaction",
                        "warn",
                    ))
                    logger.warning("Blockchain not fully configured, using mock transaction for safety")
                else:
                    await _append_logs(("EXECUTING REAL BLOCKCHAIN TRANSACTION...", "warn"))
                    transactor = PayoutTransactor(
                        rpc_url=settings.rpc_url,
                        contract_address=settings.contract_address,
                        chain_id=settings.chain_id,
                    )
                    amount_units = int(float(decision.payout_amount_usdc) * 1e6)
                    intent_id = await payout_guard.begin_intent(
                        _event_id(event), decision.payout_amount_usdc, ngo_selected.address
                    )
                    try:
                        tx_hash = transactor.send_payout(
                            to_address=ngo_selected.address,
                            amount_units=amount_units,
                            reason=f"Disaster: {event.description[:100]}",
                        )
                    except Exception as send_error:
                        raise payout_guard.PayoutOutcomeUnknown(str(send_error)) from send_error
                    if not tx_hash:
                        raise payout_guard.PayoutOutcomeUnknown("no tx hash returned")
                    try:
                        await payout_guard.mark_sent(intent_id, tx_hash)
                    except Exception as ledger_error:
                        logger.critical("Payout SENT (%s) but ledger update failed: %s", tx_hash, ledger_error)
                    await _append_logs((f"REAL BLOCKCHAIN TRANSACTION CONFIRMED: {tx_hash}", "ok"))
                    logger.info(f"Real blockchain transaction executed: {tx_hash}")
            except payout_guard.PayoutOutcomeUnknown as unknown:
                logger.critical("Payout outcome unknown for event %s: %s", _event_id(event), unknown)
                await _append_logs((
                    f"PAYOUT OUTCOME UNKNOWN ({unknown}). Real payouts are halted until an operator checks the chain.",
                    "fail",
                ))
                return ProcessingResult(event=event, ai_decision=decision, status="payout_pending_review")
            except Exception as tx_error:
                logger.error(f"Blockchain transaction error: {tx_error}")
                await _append_logs((f"BLOCKCHAIN TRANSACTION FAILED: {tx_error}", "fail"))
                return ProcessingResult(event=event, ai_decision=decision, status="failed_transaction")

        decision.tx_hash = tx_hash
        payout_timestamp = datetime.now(timezone.utc)

        async for session in get_session():
            for text in (
                f"STEP 5: PAYOUT COMPLETE - {decision.payout_amount_usdc} USDC",
                f"NGO RECIPIENT: {ngo_selected.name} | Address: {ngo_selected.address}",
                f"PAYOUT TIMESTAMP: {payout_timestamp.strftime('%Y-%m-%d %H:%M:%S UTC')}",
                f"TRANSACTION HASH: {tx_hash}",
            ):
                session.add(SentinelLog(text=text, status="ok"))

            session.add(
                SentinelEventDB(
                    external_id=event.raw.get("id", "unknown"),
                    disaster_type=event.disaster_type,
                    description=event.description,
                    lat=event.location[0],
                    lon=event.location[1],
                    severity=event.severity,
                    processed=True,
                    payout_tx=tx_hash,
                    payout_amount=decision.payout_amount_usdc,
                    ai_confidence=int(decision.confidence_score),
                    ai_reasoning=decision.reasoning,
                    ngo_name=ngo_selected.name,
                    ngo_address=ngo_selected.address,
                    ngo_id=ngo_selected.id,
                    payout_timestamp=payout_timestamp,
                )
            )
            await session.commit()

    except Exception as e:
        logger.error(f"Payout error: {e}")
        await _append_logs((f"PAYOUT FAILED: {e}", "fail"))
        return ProcessingResult(event=event, ai_decision=decision, status="failed")

    return ProcessingResult(event=event, ai_decision=decision, status="completed")


_norm = normalize_text
_trigger_bucket = trigger_bucket


def _event_id(event: SourceEvent) -> str:
    return compute_event_id(event.source, event.disaster_type, event.description, event.location)


def _event_out(event: SourceEvent, eid: str) -> dict:
    return {
        "id": eid,
        "source": event.source,
        "disaster_type": event.disaster_type,
        "description": event.description,
        "location": [event.location[0], event.location[1]],
        "severity": event.severity,
        "raw": event.raw,
        "bucket": trigger_bucket(event.disaster_type),
    }


class AnalyzeRequest(BaseModel):
    id: str
    source: str
    disaster_type: str
    description: str
    location: List[float]
    raw: dict
    severity: Optional[str] = None


@app.post("/simulate")
async def simulate(req: SimulationRequest, is_admin: bool = Depends(payout_guard.optional_admin)):
    await _append_logs(("SYSTEM: STARTING SCAN SEQUENCE...", "ok"))
    result = IngestionSwitchboard().ingest()

    events_to_process = result.events
    if req.scenario_type:
        want = normalize_text(req.scenario_type)
        events_to_process = [
            e for e in result.events
            if trigger_bucket(e.disaster_type) == want or normalize_text(e.disaster_type) == want
        ]

    if result.logs:
        await _append_logs(*((log, "ok") for log in result.logs))

    if not events_to_process:
        await _append_logs(("SCAN COMPLETE: NO ACTIONABLE EVENTS", "warn"))
        return {"message": "No events found", "events": []}

    results = [await process_event_pipeline(event, allow_real_tx=is_admin) for event in events_to_process]
    return {"message": "Scan complete", "results": results}


@app.get("/live/ingest")
async def live_ingest():
    """LIVE war-room endpoint: returns current source statuses + actionable events."""
    if settings.sentinel_mode != "LIVE":
        raise HTTPException(status_code=400, detail="Not in LIVE mode")

    result = IngestionSwitchboard().ingest()
    if result.logs:
        await _append_logs(*((log, "ok") for log in result.logs))

    events_out: list[dict] = []
    for ev in result.events:
        eid = _event_id(ev)
        out = _event_out(ev, eid)
        LIVE_EVENT_CACHE[eid] = out
        events_out.append(out)

    return {"mode": result.mode, "logs": result.logs, "events": events_out}


@app.post("/analyze")
async def analyze(req: AnalyzeRequest, is_admin: bool = Depends(payout_guard.optional_admin)):
    """Analyze a selected live event via Gemini + (optional) payout."""
    ev = SourceEvent(
        source=req.source,
        disaster_type=req.disaster_type,
        description=req.description,
        location=(req.location[0], req.location[1]),
        raw=req.raw,
        severity=req.severity,
    )
    res = await process_event_pipeline(ev, allow_real_tx=is_admin)
    return {"result": res}


@app.get("/statistics")
async def get_statistics():
    """Get comprehensive statistics for the dashboard."""
    async for session in get_session():
        all_events = (await session.execute(select(SentinelEventDB))).scalars().all()
        payout_list = [e for e in all_events if e.payout_tx is not None]
        total_amount = sum(float(p.payout_amount or 0) for p in payout_list)

        last_payout = None
        if payout_list:
            last = max(payout_list, key=lambda p: p.payout_timestamp or p.timestamp)
            last_payout = {
                "timestamp": (last.payout_timestamp or last.timestamp).isoformat(),
                "amount": last.payout_amount,
                "ngo_name": last.ngo_name,
                "ngo_address": last.ngo_address,
                "disaster_type": last.disaster_type,
            }

        events_by_type = dict(Counter(trigger_bucket(e.disaster_type) for e in all_events))
        uptime_seconds = (datetime.now(timezone.utc) - STARTUP_TIME).total_seconds()
        initial_vault_balance = POLICY.vault_balance_usdc

        return {
            "total_events_processed": len(all_events),
            "total_payouts": len(payout_list),
            "total_payout_amount": total_amount,
            "vault_balance": max(0.0, initial_vault_balance - total_amount),
            "initial_vault_balance": initial_vault_balance,
            "events_by_type": events_by_type,
            "uptime_seconds": uptime_seconds,
            "mode": settings.sentinel_mode,
            "last_updated": datetime.now(timezone.utc).isoformat(),
            "last_payout": last_payout,
        }


@app.get("/history")
async def get_history(limit: int = 20):
    """Get recent event history with AI decisions and payouts."""
    async for session in get_session():
        result = await session.execute(
            select(SentinelEventDB).order_by(desc(SentinelEventDB.timestamp)).limit(limit)
        )
        events = result.scalars().all()
        return {
            "events": [
                {
                    "id": e.id,
                    "external_id": e.external_id,
                    "timestamp": e.timestamp.isoformat(),
                    "disaster_type": e.disaster_type,
                    "description": e.description,
                    "lat": e.lat,
                    "lon": e.lon,
                    "severity": e.severity,
                    "processed": e.processed,
                    "payout_tx": e.payout_tx,
                    "payout_amount": e.payout_amount,
                    "ai_confidence": e.ai_confidence,
                    "ai_reasoning": e.ai_reasoning,
                    "bucket": trigger_bucket(e.disaster_type),
                    "ngo_name": e.ngo_name,
                    "ngo_address": e.ngo_address,
                    "ngo_id": e.ngo_id,
                    "payout_timestamp": e.payout_timestamp.isoformat() if e.payout_timestamp else None,
                }
                for e in events
            ]
        }


@app.get("/policy")
async def get_policy():
    """Get current parametric policy configuration."""
    async for session in get_session():
        _, spent, _ = await _get_payout_summary(session)
        return {
            "max_payout_usdc": POLICY.max_payout_usdc,
            "vault_balance_usdc": max(0.0, POLICY.vault_balance_usdc - spent),
            "triggers": POLICY.triggers,
            "high_risk_zones": POLICY.high_risk_zones,
            "ai_confidence_threshold": POLICY.ai_confidence_threshold,
            "ai_model": "gemini-1.5-flash",
            "data_sources": ["GDACS", "NASA EONET", "NOAA NWS"],
        }


@app.get("/sources/status")
async def get_source_status():
    """Get real-time status of all data sources."""
    return {
        "sources": SOURCE_STATUS_CACHE,
        "mode": settings.sentinel_mode,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }


@app.get("/payouts/pending", dependencies=[Depends(payout_guard.require_admin)])
async def pending_payouts():
    """Real payouts whose outcome is unknown; they halt further real payouts."""
    return {"pending": await payout_guard.list_pending()}


@app.post("/policy/update", dependencies=[Depends(payout_guard.require_admin)])
async def update_policy(
    max_payout: Optional[int] = None,
    confidence_threshold: Optional[int] = None,
):
    """Update policy parameters (demo-only, would be governance-controlled in prod)."""
    if max_payout is not None:
        if max_payout < 0:
            raise HTTPException(status_code=400, detail="max_payout must be non-negative")
        POLICY.max_payout_usdc = max_payout
    if confidence_threshold is not None:
        if not 0 <= confidence_threshold <= 100:
            raise HTTPException(status_code=400, detail="confidence_threshold must be between 0 and 100")
        POLICY.ai_confidence_threshold = confidence_threshold
    return {"status": "updated", "policy": POLICY.model_dump()}


class ModeToggleRequest(BaseModel):
    mode: str  # "LIVE" or "MOCK"


@app.post("/mode/toggle", dependencies=[Depends(payout_guard.require_admin)])
async def toggle_mode(req: ModeToggleRequest):
    """Toggle between LIVE and MOCK modes at runtime."""
    new_mode = req.mode.upper()
    if new_mode not in ("LIVE", "MOCK"):
        raise HTTPException(status_code=400, detail="Mode must be LIVE or MOCK")

    global settings
    os.environ["SENTINEL_MODE"] = new_mode
    get_settings.cache_clear()
    settings = get_settings()
    logger.info(f"Mode toggled to: {new_mode}")
    return {
        "status": "success",
        "mode": settings.sentinel_mode,
        "message": f"Switched to {new_mode} mode",
    }


@app.get("/mode")
async def get_mode():
    """Get current mode."""
    return {"mode": settings.sentinel_mode}


@app.get("/ngos")
async def list_ngos():
    """List all verified NGOs."""
    ngos = ngo_manager.list_all_verified()
    return {
        "ngos": [
            {
                "id": ngo.id,
                "name": ngo.name,
                "address": ngo.address,
                "disaster_types": ngo.disaster_types,
                "regions": ngo.regions,
                "description": ngo.description,
            }
            for ngo in ngos
        ],
        "total": len(ngos),
    }


class EligibleNGOsRequest(BaseModel):
    disaster_type: str
    location: List[float]
    severity: Optional[str] = None


@app.post("/ngos/eligible")
async def get_eligible_ngos(req: EligibleNGOsRequest):
    """Get all eligible NGOs for a specific disaster."""
    eligible, selected = ngo_manager.get_eligible(
        disaster_type=req.disaster_type,
        location=(req.location[0], req.location[1]),
        severity=req.severity,
    )
    return {
        "eligible": eligible,
        "selected": {
            "id": selected.id,
            "name": selected.name,
            "address": selected.address,
            "reason": "Selected based on region match and disaster type support",
        } if selected else None,
        "total_eligible": len(eligible),
    }
