"""NGO Verification and Selection Manager.

Handles pre-verified NGO wallets, O(1) address lookup, and deterministic recipient selection.
"""
import json
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, FrozenSet, List, Optional, Tuple

logger = logging.getLogger(__name__)

_ETH_ADDR_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")


@dataclass
class NGO:
    id: str
    name: str
    address: str
    verified: bool
    disaster_types: List[str]
    regions: List[str]
    description: str


class NGOManager:
    """Manages pre-verified NGO wallets and selection logic."""

    def __init__(self, ngos_path: Optional[Path] = None):
        self.ngos_path = ngos_path or Path(__file__).resolve().parent.parent / "data" / "ngos.json"
        self._ngos: List[NGO] = []
        self._by_address: Dict[str, NGO] = {}
        self._verified_addrs: FrozenSet[str] = frozenset()
        self._verified: Tuple[NGO, ...] = ()
        self._verified_index: Tuple[Tuple[NGO, Tuple[str, ...], FrozenSet[str]], ...] = ()
        self._select_cache: Dict[Tuple[str, str], Optional[NGO]] = {}
        self._load_ngos()

    def _load_ngos(self) -> None:
        """Load NGOs from JSON file and build lookup indexes."""
        try:
            if not self.ngos_path.exists():
                logger.warning(f"NGO file not found at {self.ngos_path}, using empty list")
                self._rebuild_indexes([])
                return

            with open(self.ngos_path, "r") as f:
                data = json.load(f)

            ngos = [
                NGO(
                    id=item["id"],
                    name=item["name"],
                    address=item["address"],
                    verified=bool(item.get("verified", False)),
                    disaster_types=item.get("disaster_types", []),
                    regions=item.get("regions", []),
                    description=item.get("description", ""),
                )
                for item in data
            ]
            self._rebuild_indexes(ngos)
            logger.info(f"Loaded {len(self._ngos)} NGOs from {self.ngos_path}")
        except Exception as e:
            logger.error(f"Failed to load NGOs: {e}")
            self._rebuild_indexes([])

    def _rebuild_indexes(self, ngos: List[NGO]) -> None:
        self._ngos = ngos
        self._by_address = {ngo.address.lower(): ngo for ngo in ngos}
        verified = tuple(ngo for ngo in ngos if ngo.verified)
        self._verified = verified
        self._verified_addrs = frozenset(ngo.address.lower() for ngo in verified)
        self._verified_index = tuple(
            (ngo, tuple(dt.lower() for dt in ngo.disaster_types if dt), frozenset(ngo.regions))
            for ngo in verified
        )
        self._select_cache.clear()

    def is_verified(self, address: str) -> bool:
        """O(1) check if an address belongs to a verified NGO."""
        return address.lower() in self._verified_addrs

    def get_ngo_by_address(self, address: str) -> Optional[NGO]:
        """O(1) lookup of NGO by wallet address."""
        return self._by_address.get(address.lower())

    @staticmethod
    def _matches_disaster(disaster_lower: str, ngo_types: Tuple[str, ...]) -> bool:
        for dt in ngo_types:
            if dt in disaster_lower or disaster_lower in dt:
                return True
        return False

    def select_recipient(
        self,
        disaster_type: str,
        location: Tuple[float, float],
        severity: Optional[str] = None,
    ) -> Optional[NGO]:
        """Select the most appropriate verified NGO for a disaster.

        Selection priority:
        1. Must be verified and support `disaster_type` (non-empty)
        2. Prefer region-specific NGOs matching `location`
        3. Fall back to global NGOs
        4. Last resort: first matching verified NGO
        """
        disaster_lower = (disaster_type or "").strip().lower()
        if not disaster_lower:
            return None

        region = self._get_region(location[0], location[1])
        cache_key = (disaster_lower, region)
        if cache_key in self._select_cache:
            return self._select_cache[cache_key]

        first_match: Optional[NGO] = None
        global_match: Optional[NGO] = None
        region_match: Optional[NGO] = None

        for ngo, ngo_types, regions in self._verified_index:
            if not self._matches_disaster(disaster_lower, ngo_types):
                continue
            if first_match is None:
                first_match = ngo
            if region != "global" and region in regions:
                region_match = ngo
                break
            if global_match is None and "global" in regions:
                global_match = ngo

        selected = region_match or global_match or first_match
        if selected is None:
            logger.warning(f"No verified NGOs found for disaster type: {disaster_type}")
        else:
            logger.info(f"Selected NGO: {selected.name} (region: {region})")

        self._select_cache[cache_key] = selected
        return selected

    def get_eligible(
        self,
        disaster_type: str,
        location: Tuple[float, float],
        severity: Optional[str] = None,
    ) -> Tuple[List[Dict[str, object]], Optional[NGO]]:
        """Return all verified NGOs eligible for a disaster plus the selected recipient."""
        disaster_lower = (disaster_type or "").strip().lower()
        if not disaster_lower:
            return [], None

        region = self._get_region(location[0], location[1])
        eligible: List[Dict[str, object]] = []
        for ngo, ngo_types, regions in self._verified_index:
            if not self._matches_disaster(disaster_lower, ngo_types):
                continue
            eligible.append({
                "id": ngo.id,
                "name": ngo.name,
                "address": ngo.address,
                "disaster_types": ngo.disaster_types,
                "regions": ngo.regions,
                "description": ngo.description,
                "region_match": (region in regions) or ("global" in regions),
                "is_ingo": "international" in ngo.name.lower() or "global" in regions,
            })

        selected = self.select_recipient(disaster_type, location, severity)
        return eligible, selected

    def _get_region(self, lat: float, lon: float) -> str:
        """Determine region from coordinates (narrower boxes checked before broader ones)."""
        if 10 <= lat <= 50 and 100 <= lon <= 150:
            return "asia"
        if 25 <= lat <= 50 and -100 <= lon <= -70:
            return "us"
        if 25 <= lat <= 50 and -130 <= lon <= -65:
            return "north_america"
        if -50 <= lat <= 50 and -180 <= lon <= 180:
            return "pacific"
        return "global"

    def validate_address(self, address: str) -> Tuple[bool, Optional[str]]:
        """Validate Ethereum address format and verification status."""
        if not address:
            return False, "Address is empty"

        addr = address.strip()
        if not addr.startswith("0x"):
            return False, "Address must start with 0x"
        if len(addr) != 42:
            return False, f"Address must be 42 characters (got {len(addr)})"
        if not _ETH_ADDR_RE.match(addr):
            return False, "Address contains invalid hex characters"
        if not self.is_verified(addr):
            return False, f"Address {addr} is not a verified NGO wallet"

        return True, None

    def list_all_verified(self) -> List[NGO]:
        """Get all verified NGOs."""
        return list(self._verified)
