"""Voice UI controllers.

ManualController     the owner presses the provider's own Voice button in the viewer.
                     Voice state is inferred from evidence (the browser capturing the
                     phone microphone), never from a click.
ExtensionController  a reviewed MV3 extension inside the remote Chromium reports the
                     visible Voice UI state and presses the visible Start/End controls
                     on request. Fails closed on ambiguity, login prompts or limits.

Gate: against target=chatgpt, any controller requires VOICEREC_G0_APPROVED=true
(enforced in Settings.validate).
"""

from __future__ import annotations

import json
import secrets
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

PROFILE_DIR = Path(__file__).parent / "profiles"
REPORT_STALE_S = 4.0


@dataclass
class ControlResult:
    ok: bool
    verified: bool
    evidence: List[str] = field(default_factory=list)
    error: Optional[str] = None

    def to_dict(self) -> dict:
        return {"ok": self.ok, "verified": self.verified, "evidence": self.evidence, "error": self.error}


def load_profile(name: str) -> Dict[str, Any]:
    if not name.replace("_", "").replace("-", "").isalnum():
        raise ValueError("invalid profile name")
    with open(PROFILE_DIR / f"{name}.json") as fh:
        return json.load(fh)


class ManualController:
    mode = "manual"

    def __init__(self) -> None:
        self.ui_state = "unknown"

    def start_voice(self, timeout: float) -> ControlResult:
        return ControlResult(True, False, ["manual: owner starts Voice in the viewer"])

    def end_voice(self, timeout: float) -> ControlResult:
        return ControlResult(False, False, [], "manual mode cannot end Voice; end it in the viewer")

    def status(self) -> Dict[str, Any]:
        return {"mode": self.mode, "ui_state": "unknown", "connected": None, "blocking": []}


class BridgeState:
    """Shared between the localhost HTTP bridge thread and the supervisor."""

    def __init__(self, profile: Dict[str, Any]):
        self.profile = profile
        self.lock = threading.Lock()
        self.report: Optional[Dict[str, Any]] = None
        self.report_at: Optional[float] = None
        self.pending: Optional[Dict[str, Any]] = None
        self.acks: Dict[str, Dict[str, Any]] = {}

    def on_report(self, report: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        with self.lock:
            self.report = {k: report.get(k) for k in (
                "profile", "url_ok", "voice", "start_visible", "end_visible", "blocking",
                "ambiguous", "version")}
            self.report_at = time.monotonic()
            ack = report.get("ack")
            if isinstance(ack, dict) and isinstance(ack.get("id"), str):
                self.acks[ack["id"]] = {"result": str(ack.get("result"))[:40], "at": time.monotonic()}
                if self.pending and self.pending["id"] == ack["id"]:
                    self.pending = None
            return dict(self.pending) if self.pending else None

    def issue(self, command: str) -> str:
        cid = secrets.token_hex(8)
        with self.lock:
            self.pending = {"id": cid, "command": command}
        return cid

    def snapshot(self) -> Dict[str, Any]:
        with self.lock:
            fresh = self.report_at is not None and time.monotonic() - self.report_at < REPORT_STALE_S
            return {"report": dict(self.report) if self.report else None, "fresh": fresh,
                    "age_s": None if self.report_at is None else round(time.monotonic() - self.report_at, 1)}


class ExtensionController:
    mode = "extension"

    def __init__(self, state: BridgeState):
        self.state = state

    def _wait(self, cid: str, want: str, timeout: float) -> ControlResult:
        deadline = time.monotonic() + timeout
        evidence: List[str] = []
        while time.monotonic() < deadline:
            snap = self.state.snapshot()
            rep = snap["report"] or {}
            ack = self.state.acks.get(cid)
            if ack and ack["result"] != "clicked":
                return ControlResult(False, False, evidence, f"control {ack['result']}")
            if ack and "clicked" not in evidence:
                evidence.append("clicked")
            if snap["fresh"] and rep.get("blocking"):
                return ControlResult(False, False, evidence, f"provider_blocked: {rep['blocking']}")
            if snap["fresh"] and rep.get("ambiguous"):
                return ControlResult(False, False, evidence, f"ambiguous_ui: {rep['ambiguous']}")
            if ack and snap["fresh"] and rep.get("voice") == want:
                evidence.append(f"ui_state={want}")
                return ControlResult(True, True, evidence)
            time.sleep(0.2)
        return ControlResult(False, False, evidence, f"timeout waiting for voice={want}")

    def _precheck(self) -> Optional[str]:
        snap = self.state.snapshot()
        rep = snap["report"]
        if not snap["fresh"] or not rep:
            return "extension_disconnected: no fresh report from the browser extension"
        if not rep.get("url_ok"):
            return "unexpected_page: the browser is not on the configured provider page"
        if rep.get("blocking"):
            return f"provider_blocked: {rep['blocking']}"
        if rep.get("ambiguous"):
            return f"ambiguous_ui: {rep['ambiguous']}"
        if not self.state.profile.get("verified"):
            return f"profile_unverified: UI profile {self.state.profile.get('name')} has not been verified"
        return None

    def start_voice(self, timeout: float) -> ControlResult:
        err = self._precheck()
        if err:
            return ControlResult(False, False, [], err)
        rep = self.state.snapshot()["report"] or {}
        if rep.get("voice") == "active":
            return ControlResult(True, True, ["already active"])
        if not rep.get("start_visible"):
            return ControlResult(False, False, [], "start control not visible")
        return self._wait(self.state.issue("start_voice"), "active", timeout)

    def end_voice(self, timeout: float) -> ControlResult:
        snap = self.state.snapshot()
        rep = snap["report"] or {}
        if snap["fresh"] and rep.get("voice") == "idle":
            return ControlResult(True, True, ["already idle"])
        if not snap["fresh"]:
            return ControlResult(False, False, [], "extension_disconnected")
        return self._wait(self.state.issue("end_voice"), "idle", timeout)

    def status(self) -> Dict[str, Any]:
        snap = self.state.snapshot()
        rep = snap["report"] or {}
        return {"mode": self.mode, "ui_state": rep.get("voice", "unknown") if snap["fresh"] else "unknown",
                "connected": snap["fresh"], "blocking": rep.get("blocking") or [],
                "ambiguous": rep.get("ambiguous") or [], "report_age_s": snap["age_s"],
                "profile": self.state.profile.get("name"),
                "profile_verified": bool(self.state.profile.get("verified"))}
