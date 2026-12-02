"""Loopback-only HTTP bridge for the in-browser extension, plus the local test page.

Listens on 127.0.0.1 inside the browser container; never published. Control
endpoints require the per-boot token (custom header => browsers must preflight,
and no CORS preflight is ever answered, so web pages cannot call them).

  GET  /testvoice/          synthetic Voice test page (the authorised pre-G0 target)
  GET  /control/profile     UI profile for the extension          [token]
  POST /control/report      extension state report -> next command [token]
"""

from __future__ import annotations

import hmac
import json
import logging
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Optional

from app.control.controllers import BridgeState

log = logging.getLogger("voicerec.bridge")
TESTVOICE_DIR = Path(__file__).parent / "testvoice"
MAX_BODY = 16 * 1024


def make_handler(state: BridgeState, token: str):
    class Handler(BaseHTTPRequestHandler):
        server_version = "voicerec-bridge"
        sys_version = ""

        def log_message(self, fmt, *args):  # no request logging (URLs may carry state)
            return

        def _send(self, code: int, body: bytes, ctype: str = "application/json") -> None:
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.end_headers()
            self.wfile.write(body)

        def _json(self, code: int, obj) -> None:
            self._send(code, json.dumps(obj).encode())

        def _authorised(self) -> bool:
            supplied = self.headers.get("X-Voicerec-Token", "")
            origin = self.headers.get("Origin")
            if origin and not origin.startswith("chrome-extension://"):
                return False
            return bool(token) and hmac.compare_digest(supplied, token)

        def do_GET(self):  # noqa: N802
            if self.path in ("/testvoice", "/testvoice/", "/testvoice/index.html"):
                page = (TESTVOICE_DIR / "index.html").read_bytes()
                return self._send(200, page, "text/html; charset=utf-8")
            if self.path == "/control/profile":
                if not self._authorised():
                    return self._json(403, {"error": "forbidden"})
                return self._json(200, state.profile)
            return self._json(404, {"error": "not found"})

        def do_POST(self):  # noqa: N802
            if self.path != "/control/report":
                return self._json(404, {"error": "not found"})
            if not self._authorised():
                return self._json(403, {"error": "forbidden"})
            try:
                length = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                length = 0
            if length <= 0 or length > MAX_BODY:
                return self._json(400, {"error": "bad length"})
            try:
                report = json.loads(self.rfile.read(length))
                if not isinstance(report, dict):
                    raise ValueError
            except ValueError:
                return self._json(400, {"error": "bad json"})
            command = state.on_report(report)
            return self._json(200, {"command": command})

        def do_OPTIONS(self):  # noqa: N802 - never grant CORS
            return self._json(405, {"error": "no"})

    return Handler


class Bridge:
    def __init__(self, host: str, port: int, state: BridgeState, token: str):
        if host not in ("127.0.0.1", "::1", "localhost"):
            raise ValueError("bridge must bind to loopback only")
        self.server = ThreadingHTTPServer((host, port), make_handler(state, token))
        self.server.daemon_threads = True
        self.thread: Optional[threading.Thread] = None

    def start(self) -> None:
        self.thread = threading.Thread(target=self.server.serve_forever, name="bridge", daemon=True)
        self.thread.start()

    def stop(self) -> None:
        self.server.shutdown()
        self.server.server_close()


def read_token(path: Path) -> str:
    try:
        token = Path(path).read_text().strip()
    except FileNotFoundError:
        return ""
    return token if len(token) >= 32 else ""
