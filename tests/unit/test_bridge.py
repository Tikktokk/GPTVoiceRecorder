"""Extension bridge and ExtensionController (fail-closed behaviour)."""

from __future__ import annotations

import json
import secrets
import threading
import time
import urllib.error
import urllib.request

import pytest

from app.control.bridge import Bridge
from app.control.controllers import BridgeState, ExtensionController, load_profile


@pytest.fixture
def bridge():
    token = secrets.token_hex(32)
    state = BridgeState(load_profile("testvoice"))
    b = Bridge("127.0.0.1", 0, state, token)
    b.start()
    port = b.server.server_address[1]
    yield state, token, port
    b.stop()


def req(port, path, token=None, body=None, origin=None):
    r = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method="POST" if body is not None else "GET",
                               data=json.dumps(body).encode() if body is not None else None)
    if token:
        r.add_header("X-Voicerec-Token", token)
    if origin:
        r.add_header("Origin", origin)
    if body is not None:
        r.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(r, timeout=5) as resp:
            return resp.status, json.loads(resp.read() or b"null") if "json" in resp.headers.get(
                "Content-Type", "") else resp.read()
    except urllib.error.HTTPError as e:
        return e.code, None


def test_bridge_refuses_non_loopback():
    with pytest.raises(ValueError):
        Bridge("0.0.0.0", 0, BridgeState({}), "x" * 64)


def test_token_and_origin_required(bridge):
    state, token, port = bridge
    assert req(port, "/control/profile")[0] == 403
    assert req(port, "/control/profile", token="wrong")[0] == 403
    assert req(port, "/control/profile", token=token, origin="https://evil.example")[0] == 403
    code, prof = req(port, "/control/profile", token=token, origin="chrome-extension://abc")
    assert code == 200 and prof["name"] == "testvoice"
    assert req(port, "/testvoice/")[0] == 200      # the test page itself is public on loopback


class FakeExtension(threading.Thread):
    """Plays the content script: reports state, executes commands."""

    def __init__(self, port, token, start_works=True, blocking=None):
        super().__init__(daemon=True)
        self.port, self.token = port, token
        self.voice = "idle"
        self.start_works = start_works
        self.blocking = blocking or []
        self.ack = None
        self.stop_flag = False

    def run(self):
        while not self.stop_flag:
            rep = {"profile": "testvoice", "url_ok": True, "voice": self.voice,
                   "start_visible": self.voice == "idle", "end_visible": self.voice == "active",
                   "blocking": self.blocking, "ambiguous": []}
            if self.ack:
                rep["ack"] = self.ack
            code, resp = req(self.port, "/control/report", self.token, rep)
            if self.ack:
                self.ack = None
            cmd = (resp or {}).get("command")
            if cmd:
                if cmd["command"] == "start_voice" and self.start_works:
                    self.voice = "active"
                elif cmd["command"] == "end_voice":
                    self.voice = "idle"
                self.ack = {"id": cmd["id"], "result": "clicked"}
            time.sleep(0.1)


def test_controller_start_and_end_verified(bridge):
    state, token, port = bridge
    ext = FakeExtension(port, token)
    ext.start()
    time.sleep(0.3)
    c = ExtensionController(state)
    r = c.start_voice(5)
    assert r.ok and r.verified and "ui_state=active" in r.evidence
    assert c.status()["ui_state"] == "active"
    r = c.end_voice(5)
    assert r.ok and r.verified
    ext.stop_flag = True


def test_controller_fails_closed_on_click_without_state_change(bridge):
    state, token, port = bridge
    ext = FakeExtension(port, token, start_works=False)
    ext.start()
    time.sleep(0.3)
    r = ExtensionController(state).start_voice(1.5)
    assert not r.ok and "timeout" in r.error
    ext.stop_flag = True


def test_controller_fails_closed_on_limit(bridge):
    state, token, port = bridge
    ext = FakeExtension(port, token, blocking=["limit"])
    ext.start()
    time.sleep(0.3)
    r = ExtensionController(state).start_voice(2)
    assert not r.ok and r.error.startswith("provider_blocked")
    ext.stop_flag = True


def test_controller_without_extension(bridge):
    state, _token, _port = bridge
    r = ExtensionController(state).start_voice(1)
    assert not r.ok and r.error.startswith("extension_disconnected")


def test_unverified_profile_refused():
    state = BridgeState(load_profile("chatgpt"))
    state.on_report({"profile": "chatgpt", "url_ok": True, "voice": "idle", "start_visible": True,
                     "blocking": [], "ambiguous": []})
    r = ExtensionController(state).start_voice(1)
    assert not r.ok and r.error.startswith("profile_unverified")
