"""Measures how long a LIVE scan stalls unrelated endpoints.

Starts a mock upstream (GDACS/EONET/NWS) and the API, loops /live/ingest,
and probes /mode (and optionally /status) while scans are running.

    PYTHONPATH=. python bench/ingest_event_loop.py --delay 0.3 --mode ok
    PYTHONPATH=. python bench/ingest_event_loop.py --delay 0.3 --scan-callers 3 --pollers 20 --endpoint /status

--mode: ok | 500 | drop (close the socket without answering)
"""
from __future__ import annotations

import argparse
import asyncio
import http.server
import json
import os
import socket
import socketserver
import statistics
import subprocess
import sys
import tempfile
import threading
import time

import httpx

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
APP_PORT, UP_PORT = 9910, 9911


def serve_upstream(delay: float, mode: str) -> socketserver.TCPServer:
    class Handler(http.server.BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a):
            pass

        def do_GET(self):
            time.sleep(delay)
            if mode == "drop":
                self.close_connection = True
                self.connection.shutdown(socket.SHUT_RDWR)
                return
            if mode == "500":
                self.send_response(500)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            if "rss" in self.path:
                body = b'<?xml version="1.0"?><rss><channel></channel></rss>'
            elif "alerts" in self.path:
                body = json.dumps({"features": []}).encode()
            else:
                body = json.dumps({"events": []}).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    class Server(socketserver.ThreadingMixIn, http.server.HTTPServer):
        daemon_threads = True

    srv = Server(("127.0.0.1", UP_PORT), Handler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


APP_SRC = f"""
import os, sys
os.environ["SENTINEL_MODE"] = "LIVE"
sys.path.insert(0, {REPO!r})
import backend.services.ingestion as ing
b = "http://127.0.0.1:{UP_PORT}"
ing.GDACS_RSS_URL = b + "/rss"; ing.EONET_URL = b + "/events"; ing.NWS_ALERTS_URL = b + "/alerts"
import uvicorn
from backend.main import app
uvicorn.run(app, host="127.0.0.1", port={APP_PORT}, log_level="warning")
"""


async def run(args) -> dict:
    probes: list[float] = []
    scans: list[float] = []
    statuses: dict[int, int] = {}
    stop = False
    base = f"http://127.0.0.1:{APP_PORT}"
    limits = httpx.Limits(max_connections=200)
    async with httpx.AsyncClient(base_url=base, timeout=300, limits=limits) as c:
        for _ in range(900):
            try:
                await c.get("/mode")
                break
            except httpx.TransportError:
                await asyncio.sleep(0.1)
        await asyncio.sleep(args.settle)  # let the startup poll finish

        async def scan_loop():
            while not stop:
                t = time.perf_counter()
                r = await c.get("/live/ingest")
                scans.append(time.perf_counter() - t)
                statuses[r.status_code] = statuses.get(r.status_code, 0) + 1

        async def poller():
            while not stop:
                s = time.perf_counter()
                await c.get(args.endpoint)
                probes.append((time.perf_counter() - s) * 1000)
                await asyncio.sleep(args.interval)

        tasks = [asyncio.create_task(scan_loop()) for _ in range(args.scan_callers)]
        if args.scan_callers:
            await asyncio.sleep(0.2)
        tasks += [asyncio.create_task(poller()) for _ in range(args.pollers)]
        await asyncio.sleep(args.duration)
        stop = True
        for t in tasks:
            t.cancel()  # a scan against a hung upstream can outlast the run
        await asyncio.gather(*tasks, return_exceptions=True)
    probes.sort()
    return {
        "probe_median_ms": round(statistics.median(probes), 1),
        "probe_p95_ms": round(probes[int(len(probes) * 0.95)], 1),
        "probe_max_ms": round(probes[-1], 1),
        "probes": len(probes),
        "scans": len(scans),
        "scan_median_s": round(statistics.median(scans), 2) if scans else None,
        "scan_http": statuses,
    }


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--delay", type=float, default=0.3)
    p.add_argument("--mode", default="ok", choices=["ok", "500", "drop"])
    p.add_argument("--scan-callers", type=int, default=1)
    p.add_argument("--pollers", type=int, default=1)
    p.add_argument("--endpoint", default="/mode")
    p.add_argument("--interval", type=float, default=0.05)
    p.add_argument("--duration", type=float, default=8)
    p.add_argument("--settle", type=float, default=1)
    p.add_argument("--runs", type=int, default=1)
    args = p.parse_args()

    serve_upstream(args.delay, args.mode)
    for i in range(args.runs):
        with tempfile.TemporaryDirectory() as cwd:
            app = subprocess.Popen([sys.executable, "-c", APP_SRC], cwd=cwd)
            try:
                print(json.dumps(asyncio.run(run(args))), flush=True)
            finally:
                app.terminate()
                app.wait()


if __name__ == "__main__":
    main()
