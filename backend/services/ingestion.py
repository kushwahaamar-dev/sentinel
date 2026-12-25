import json
import logging
import re
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple
from xml.etree import ElementTree as ET

import httpx

from backend.config import Settings, get_settings

logger = logging.getLogger(__name__)

_NWS_ALERT_RE = re.compile(
    r"warning|watch|evac|hurricane|tornado|tropical storm|storm surge|severe thunderstorm|flash flood",
    re.IGNORECASE,
)
_NWS_POINT_RE = re.compile(
    r"warning|watch|evac|hurricane|tornado|tropical storm|storm surge",
    re.IGNORECASE,
)

GDACS_RSS_URL = "https://www.gdacs.org/xml/rss.xml"
EONET_URL = "https://eonet.gsfc.nasa.gov/api/v3/events"
OWM_ONECALL_URL = "https://api.openweathermap.org/data/3.0/onecall"
NWS_ALERTS_URL = "https://api.weather.gov/alerts/active"

HIGH_RISK_ZONES: List[Dict[str, Any]] = [
    {"name": "Miami", "lat": 25.7617, "lon": -80.1918},
    {"name": "Tokyo", "lat": 35.6764, "lon": 139.6500},
    {"name": "Manila", "lat": 14.5995, "lon": 120.9842},
]

HIGH_RISK_ZONES_US: List[Dict[str, Any]] = [
    {"name": "Miami", "lat": 25.7617, "lon": -80.1918},
    {"name": "Houston", "lat": 29.7604, "lon": -95.3698},
    {"name": "New Orleans", "lat": 29.9511, "lon": -90.0715},
    {"name": "Tampa", "lat": 27.9506, "lon": -82.4572},
]

def _http_status_label(name: str, exc: Exception) -> str:
    if isinstance(exc, httpx.HTTPStatusError):
        code = exc.response.status_code
        if code in (401, 403):
            return f"{name}: Unauthorized (check API key / plan)"
        if code == 429:
            return f"{name}: Rate Limited"
        if code == 406:
            return f"{name}: Not Acceptable (bad Accept header)"
        return f"{name}: HTTP {code}"
    if isinstance(exc, (httpx.ReadTimeout, httpx.ConnectTimeout)):
        return f"{name}: Timeout"
    if isinstance(exc, (httpx.ConnectError, httpx.NetworkError)):
        return f"{name}: Signal Lost"
    return f"{name}: Signal Lost"


def _get_json_with_retries(
    client: httpx.Client,
    url: str,
    *,
    name: str,
    params: Optional[dict] = None,
    headers: Optional[dict] = None,
    retries: int = 2,
) -> dict:
    """Robust GET+JSON with small backoff for public APIs."""
    last_exc: Optional[Exception] = None
    for attempt in range(retries + 1):
        try:
            resp = client.get(url, params=params, headers=headers)
            resp.raise_for_status()
            return resp.json()
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            if attempt < retries:
                time.sleep(0.35 * (attempt + 1))
            continue
    raise last_exc  # type: ignore[misc]


def _parse_iso8601(value: str) -> Optional[datetime]:
    """Best-effort ISO8601 parser that accepts trailing Z."""
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)
    except Exception:
        return None


@dataclass
class SourceEvent:
    source: str
    disaster_type: str
    description: str
    location: Tuple[float, float]
    raw: Dict[str, Any] = field(default_factory=dict)
    severity: Optional[str] = None  # e.g., alert level or headline


@dataclass
class IngestionResult:
    mode: str
    events: List[SourceEvent] = field(default_factory=list)
    logs: List[str] = field(default_factory=list)


class IngestionSwitchboard:
    """Route between live sources and mock scenarios based on SENTINEL_MODE."""

    def __init__(self, settings: Optional[Settings] = None, client: Optional[httpx.Client] = None) -> None:
        self.settings = settings or get_settings()
        # Slightly higher default timeout reduces false "Signal Lost" in LIVE demos.
        # Keep defaults conservative; set per-source Accept headers when needed.
        self.client = client or httpx.Client(
            headers={
                "User-Agent": "UniversalSentinel/1.0 (contact: dev@universalsentinel.local)",
                "Accept": "*/*",
            },
            timeout=20,
        )

    def fetch_gdacs(self) -> Tuple[List[SourceEvent], str]:
        ns = {
            "gdacs": "http://www.gdacs.org",
            "geo": "http://www.w3.org/2003/01/geo/wgs84_pos#",
            "georss": "http://www.georss.org/georss",
        }
        try:
            response = self.client.get(
                GDACS_RSS_URL,
                headers={
                    "Accept": "application/rss+xml, application/xml;q=0.9, text/xml;q=0.8, */*;q=0.1",
                },
            )
            response.raise_for_status()
        except Exception as exc:
            logger.warning("GDACS signal lost: %s", exc)
            return [], _http_status_label("GDACS", exc)

        events: List[SourceEvent] = []
        try:
            root = ET.fromstring(response.text)
        except ET.ParseError as exc:
            logger.error("GDACS XML parse error: %s", exc)
            return events, "GDACS: Parse Error"

        for item in root.findall("./channel/item"):
            alert_level = (item.findtext("gdacs:alertlevel", default="", namespaces=ns) or "").strip()
            if alert_level not in {"Red", "Orange"}:
                continue

            point_text = item.findtext("georss:point", default="", namespaces=ns)
            try:
                lat_str, lon_str = point_text.split()
                lat, lon = float(lat_str), float(lon_str)
            except Exception:
                continue

            event_type = (item.findtext("gdacs:eventtype", default="unknown", namespaces=ns) or "").lower()
            description = item.findtext("description", default="").strip()
            gdacs_id = (item.findtext("gdacs:eventid", default="", namespaces=ns) or "").strip()

            events.append(
                SourceEvent(
                    source="gdacs",
                    disaster_type=event_type or "unknown",
                    description=description,
                    location=(lat, lon),
                    raw={
                        "id": f"{event_type}-{gdacs_id}" if gdacs_id and event_type else None,
                        "alert_level": alert_level,
                        "title": item.findtext("title", default=""),
                        "link": item.findtext("link", default=""),
                    },
                    severity=alert_level,
                )
            )

        status = f"GDACS: {len(events)} significant alerts" if events else "GDACS: No Red/Orange alerts"
        return events, status

    def fetch_eonet(self) -> Tuple[List[SourceEvent], str]:
        params = {"status": "open", "category": "wildfires,volcanoes"}
        try:
            payload = _get_json_with_retries(
                self.client,
                EONET_URL,
                name="EONET",
                params=params,
                headers={"Accept": "application/json"},
                retries=2,
            )
        except Exception as exc:
            logger.warning("EONET signal lost: %s", exc)
            return [], _http_status_label("EONET", exc)

        now = datetime.now(timezone.utc)
        # Expand window to 7 days to catch more events (wildfires/volcanoes can persist)
        week_ago = now - timedelta(days=7)
        day_ago = now - timedelta(hours=24)

        events: List[SourceEvent] = []
        for event in payload.get("events", []):
            geometries = event.get("geometry", [])
            if not geometries:
                continue

            # Single-pass max to avoid parsing each ISO8601 timestamp twice
            latest_geom = None
            latest_ts = None
            for geom in geometries:
                ts = _parse_iso8601(geom.get("date", ""))
                if ts is not None and (latest_ts is None or ts > latest_ts):
                    latest_ts = ts
                    latest_geom = geom

            # Include events updated within the last 7 days
            if latest_geom is None or latest_ts is None or latest_ts < week_ago:
                continue

            coords = latest_geom.get("coordinates", [])
            try:
                lon, lat = float(coords[0]), float(coords[1])
            except Exception:
                continue

            # Determine severity based on how recent the update is
            if latest_ts >= day_ago:
                severity = "active"
            else:
                severity = "recent"
            events.append(
                SourceEvent(
                    source="eonet",
                    disaster_type=event.get("categories", [{}])[0].get("id", "wildfire").lower(),
                    description=event.get("title", ""),
                    location=(lat, lon),
                    raw={"geometry": geometries, "id": event.get("id"), "link": event.get("link"), "latest_date": latest_geom.get("date")},
                    severity=severity,
                )
            )

        status = f"EONET: {len(events)} events" if events else "EONET: Quiet"
        return events, status

    def fetch_owm(self) -> Tuple[List[SourceEvent], str]:
        settings = self.settings
        if not settings.owm_api_key:
            return [], "OWM: Missing API key"

        events: List[SourceEvent] = []
        failures = 0
        last_exc: Optional[Exception] = None
        for zone in HIGH_RISK_ZONES:
            try:
                response = self.client.get(
                    OWM_ONECALL_URL,
                    params={"lat": zone["lat"], "lon": zone["lon"], "appid": settings.owm_api_key},
                )
                response.raise_for_status()
                data = response.json()
            except Exception as exc:
                logger.warning("OWM signal lost for %s: %s", zone["name"], exc)
                failures += 1
                last_exc = exc
                continue

            for alert in data.get("alerts", []) or []:
                headline = alert.get("event", "").lower()
                description = alert.get("description", "")
                if "warning" in headline or "evacuation" in description.lower():
                    events.append(
                        SourceEvent(
                            source="owm",
                            disaster_type="storm",
                            description=description or headline,
                            location=(zone["lat"], zone["lon"]),
                            raw={"sender": alert.get("sender_name"), "start": alert.get("start"), "end": alert.get("end")},
                            severity=alert.get("event"),
                        )
                    )

        if failures == len(HIGH_RISK_ZONES):
            status = _http_status_label("OWM", last_exc) if last_exc else "OWM: Signal Lost"
        else:
            status = f"OWM: {len(events)} alerts" if events else "OWM: No warnings"
        return events, status

    @staticmethod
    def _parse_nws_feature(
        feat: Dict[str, Any],
        default_loc: Tuple[float, float],
        pattern: re.Pattern[str],
        check_severity: bool,
    ) -> Optional[SourceEvent]:
        props = (feat or {}).get("properties", {}) or {}
        headline = (props.get("headline") or props.get("event") or "").strip()
        description = (props.get("description") or "").strip()
        instruction = (props.get("instruction") or "").strip()
        severity = (props.get("severity") or "").strip()
        severity_lower = severity.lower()
        sender = (props.get("senderName") or "NWS").strip()

        hay = f"{headline} {description} {instruction}"
        if not (pattern.search(hay) or (check_severity and severity_lower in ("extreme", "severe"))):
            return None

        lat, lon = default_loc
        geom = feat.get("geometry") or {}
        gtype = geom.get("type")
        if gtype == "Point":
            coords = geom.get("coordinates")
            if coords and len(coords) >= 2:
                lat, lon = float(coords[1]), float(coords[0])
        elif gtype == "Polygon":
            rings = geom.get("coordinates")
            if rings and rings[0]:
                ring = rings[0]
                lon = sum(c[0] for c in ring) / len(ring)
                lat = sum(c[1] for c in ring) / len(ring)

        return SourceEvent(
            source="nws",
            disaster_type="storm",
            description=headline or description or "NWS Alert",
            location=(lat, lon),
            raw={
                "sender_name": sender,
                "headline": headline,
                "severity": severity_lower if check_severity else severity,
                "description": description,
                "instruction": instruction,
                "areaDesc": props.get("areaDesc"),
                "id": props.get("id"),
                "web": props.get("web"),
            },
            severity=(severity_lower if check_severity else severity) or headline,
        )

    def fetch_nws(self) -> Tuple[List[SourceEvent], str]:
        """
        FREE replacement for OWM alerts: NOAA/NWS active alerts (US-only).
        First tries global active alerts, then falls back to point-specific queries.
        """
        events: List[SourceEvent] = []
        default_loc = (HIGH_RISK_ZONES_US[0]["lat"], HIGH_RISK_ZONES_US[0]["lon"])

        try:
            payload = _get_json_with_retries(
                self.client,
                NWS_ALERTS_URL,
                name="NWS",
                params={},
                headers={"Accept": "application/geo+json, application/json;q=0.9"},
                retries=2,
            )

            for feat in payload.get("features", []) or []:
                ev = self._parse_nws_feature(feat, default_loc, _NWS_ALERT_RE, check_severity=True)
                if ev is not None:
                    events.append(ev)
                    if len(events) >= 20:
                        break

            status = f"NWS: {len(events)} significant alerts" if events else "NWS: No warnings"
            return events, status
        except Exception as exc:
            logger.warning("NWS global fetch failed, trying point-specific: %s", exc)
            last_exc = exc

        for zone in HIGH_RISK_ZONES_US:
            try:
                payload = _get_json_with_retries(
                    self.client,
                    NWS_ALERTS_URL,
                    name="NWS",
                    params={"point": f'{zone["lat"]},{zone["lon"]}'},
                    headers={"Accept": "application/geo+json, application/json;q=0.9"},
                    retries=1,
                )
                zone_loc = (zone["lat"], zone["lon"])
                for feat in payload.get("features", []) or []:
                    ev = self._parse_nws_feature(feat, zone_loc, _NWS_POINT_RE, check_severity=False)
                    if ev is not None:
                        events.append(ev)
            except Exception:
                continue

        if not events:
            status = _http_status_label("NWS", last_exc)
        else:
            status = f"NWS: {len(events)} alerts"
        return events, status

    def load_mock_scenarios(self, path: Path) -> Tuple[List[SourceEvent], str]:
        if not path.exists():
            return [], "Mock: scenarios file missing"

        try:
            scenarios = json.loads(path.read_text())
        except Exception as exc:
            logger.error("Mock scenarios parse error: %s", exc)
            return [], "Mock: Parse Error"

        events: List[SourceEvent] = []
        for scenario in scenarios:
            events.append(
                SourceEvent(
                    source="mock",
                    disaster_type=scenario.get("type", "unknown"),
                    description=scenario.get("description", ""),
                    location=(scenario.get("lat", 0.0), scenario.get("lon", 0.0)),
                    raw=scenario,
                    severity=scenario.get("severity"),
                )
            )
        return events, f"Mock: {len(events)} scenarios loaded"

    def ingest(self, scenarios_path: Optional[Path] = None) -> IngestionResult:
        if self.settings.sentinel_mode == "MOCK":
            events, status = self.load_mock_scenarios(
                scenarios_path or Path(__file__).resolve().parent.parent / "data" / "scenarios.json"
            )
            return IngestionResult(mode="MOCK", events=events, logs=[status, "Awaiting simulation trigger"])

        events: List[SourceEvent] = []
        logs: List[str] = []

        # Fetch all 3 live feeds concurrently to avoid serialized network latency
        with ThreadPoolExecutor(max_workers=3) as pool:
            f_gdacs = pool.submit(self.fetch_gdacs)
            f_eonet = pool.submit(self.fetch_eonet)
            f_nws = pool.submit(self.fetch_nws)
            for fut in (f_gdacs, f_eonet, f_nws):
                src_events, src_status = fut.result()
                events.extend(src_events)
                logs.append(src_status)

        return IngestionResult(mode="LIVE", events=events, logs=logs)

    def close(self) -> None:
        try:
            self.client.close()
        except Exception:
            pass
