"""Repeatable performance benchmark for Sentinel hot paths.

Run with:
    PYTHONPATH=. /Users/amar/Codes/ak/_overhaul/.venv/bin/python bench/benchmark.py
"""
from __future__ import annotations

import json
import logging
import statistics
import tempfile
import time
from pathlib import Path
from typing import Callable, List, Tuple

from backend.services.ngo_manager import NGOManager

logging.disable(logging.CRITICAL)


def _time_runs(fn: Callable[[], None], runs: int = 21, warmup: int = 3) -> Tuple[float, float, float]:
    """Return (median_ms, p25_ms, p75_ms) across `runs` timed executions."""
    for _ in range(warmup):
        fn()
    samples_ms: List[float] = []
    for _ in range(runs):
        t0 = time.perf_counter()
        fn()
        samples_ms.append((time.perf_counter() - t0) * 1000.0)
    samples_ms.sort()
    med = statistics.median(samples_ms)
    q1 = samples_ms[runs // 4]
    q3 = samples_ms[(3 * runs) // 4]
    return med, q1, q3


def _build_scaled_ngo_file(tmpdir: Path, count: int = 500) -> Path:
    base_ngos = json.loads((Path(__file__).resolve().parent.parent / "backend" / "data" / "ngos.json").read_text())
    regions_pool = [["asia"], ["us"], ["north_america"], ["pacific"], ["global"]]
    types_pool = [
        ["earthquake", "tsunami"],
        ["wildfire", "fire", "volcano"],
        ["storm", "hurricane", "flood"],
        ["earthquake", "flood", "storm", "fire"],
    ]
    scaled = list(base_ngos)
    for i in range(len(base_ngos), count):
        scaled.append({
            "id": f"ngo-scaled-{i}",
            "name": f"Relief Org {i}",
            "address": f"0x{i:040x}",
            "verified": (i % 5 != 0),
            "disaster_types": types_pool[i % len(types_pool)],
            "regions": regions_pool[i % len(regions_pool)],
            "description": f"Synthetic NGO #{i}",
        })
    p = tmpdir / "ngos_scaled.json"
    p.write_text(json.dumps(scaled))
    return p


def bench_ngo_address_lookup() -> None:
    with tempfile.TemporaryDirectory() as td:
        p = _build_scaled_ngo_file(Path(td), count=500)
        mgr = NGOManager(ngos_path=p)
        # Mix of hits (near end of list) and misses
        queries = [f"0x{i:040x}" for i in range(400, 500)] + [f"0x{i:040x}" for i in range(1000, 1100)]

        def run():
            hits = 0
            for addr in queries * 10:
                if mgr.is_verified(addr):
                    hits += 1
            assert hits > 0

        med, q1, q3 = _time_runs(run)
        print(f"ngo_is_verified (500 NGOs, 2000 lookups):    median={med:.3f} ms  IQR=[{q1:.3f}, {q3:.3f}] ms")


def bench_ngo_select_recipient() -> None:
    with tempfile.TemporaryDirectory() as td:
        p = _build_scaled_ngo_file(Path(td), count=500)
        mgr = NGOManager(ngos_path=p)
        queries = [
            ("earthquake", (35.6764, 139.6500)),
            ("volcano", (44.4280, -110.5885)),
            ("storm", (25.7617, -80.1918)),
            ("wildfire", (34.0522, -118.2437)),
            ("flood", (14.5995, 120.9842)),
            ("unknown_event", (0.0, 0.0)),
        ]

        def run():
            found = 0
            for _ in range(100):
                for dt, loc in queries:
                    if mgr.select_recipient(dt, loc) is not None:
                        found += 1
            assert found > 0

        med, q1, q3 = _time_runs(run)
        print(f"ngo_select_recipient (500 NGOs, 600 calls):  median={med:.3f} ms  IQR=[{q1:.3f}, {q3:.3f}] ms")


def bench_ngo_default_registry() -> None:
    mgr = NGOManager()
    addrs = [
        "0x2E3F4A5B6C7D8E9F0A1B2C3D4E5F6A7B8C9D0E1F",
        "0x742d35Cc6634C0532925a3b844Bc9e7595f0bEb0",
        "0x000000000000000000000000000000000000dead",
    ]

    def run():
        ok = 0
        for _ in range(3000):
            for addr in addrs:
                valid, _ = mgr.validate_address(addr)
                if valid:
                    ok += 1
        assert ok == 6000

    med, q1, q3 = _time_runs(run)
    print(f"ngo_validate_address (12 NGOs, 9000 calls):  median={med:.3f} ms  IQR=[{q1:.3f}, {q3:.3f}] ms")


if __name__ == "__main__":
    print("=== Sentinel Hot-Path Benchmark (21 runs, 3 warmup) ===")
    bench_ngo_address_lookup()
    bench_ngo_select_recipient()
    bench_ngo_default_registry()
