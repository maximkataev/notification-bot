#!/usr/bin/env python3
"""GWP relay — serves the GWP water-disconnection API to notification-bot.

GWP (gwp.ge) drops TCP from most foreign datacenter ranges, including the
OVH PL VPS where the bot runs. This tiny service runs on a host whose IP GWP
still accepts (MVPS ES) and re-serves the raw JSON list.

Standard library only — no pip, no Docker, nothing that can interfere with
the VPN (x-ui/xray) on the same machine.

    GET /disconnections   Authorization: Bearer <GWP_RELAY_TOKEN>
        200 → raw GWP JSON list (cached CACHE_TTL seconds)
        502 → GWP unreachable / bad payload (never stale data)
    GET /health           → 200 "ok" (no GWP call, no auth)

Env: GWP_RELAY_TOKEN (required), GWP_RELAY_PORT (default 8787).
"""

import hmac
import json
import logging
import os
import threading
import time
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

GWP_URL = "https://www.gwp.ge/api/Disconnect/ByCity?cityId=1"  # Tbilisi
TOKEN = os.environ["GWP_RELAY_TOKEN"]
PORT = int(os.environ.get("GWP_RELAY_PORT", "8787"))
CACHE_TTL = 300  # seconds; bot asks a few times per digest + hourly monitor

logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
logger = logging.getLogger("gwp-relay")

_cache = {"at": 0.0, "body": b""}
_lock = threading.Lock()


def fetch_gwp() -> bytes:
    """Return raw GWP JSON bytes, from cache if fresh. Raises on failure."""
    with _lock:
        if _cache["body"] and time.monotonic() - _cache["at"] < CACHE_TTL:
            return _cache["body"]
        request = urllib.request.Request(
            GWP_URL,
            headers={"Accept": "application/json", "User-Agent": "Mozilla/5.0"},
        )
        with urllib.request.urlopen(request, timeout=10) as response:
            body = response.read()
        data = json.loads(body)
        if not isinstance(data, list):
            raise ValueError(f"unexpected payload type: {type(data).__name__}")
        _cache.update(at=time.monotonic(), body=body)
        logger.info(f"fetched GWP: {len(data)} items")
        return body


class Handler(BaseHTTPRequestHandler):
    server_version = "gwp-relay"
    sys_version = ""

    def _send(self, status: int, body: bytes, content_type: str) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:  # noqa: N802 (http.server API)
        if self.path == "/health":
            self._send(200, b"ok", "text/plain")
            return
        if self.path != "/disconnections":
            self._send(404, b"not found", "text/plain")
            return

        auth = self.headers.get("Authorization", "")
        if not hmac.compare_digest(auth, f"Bearer {TOKEN}"):
            logger.warning(f"unauthorized request from {self.client_address[0]}")
            self._send(401, b"unauthorized", "text/plain")
            return

        try:
            body = fetch_gwp()
        except Exception as e:
            logger.warning(f"GWP fetch failed: {type(e).__name__}: {e}")
            error = json.dumps({"error": f"{type(e).__name__}: {e}"}).encode()
            self._send(502, error, "application/json")
            return
        self._send(200, body, "application/json; charset=utf-8")

    def log_message(self, format: str, *args) -> None:
        pass  # per-request access log is noise in journald


if __name__ == "__main__":
    logger.info(f"listening on 0.0.0.0:{PORT}")
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
