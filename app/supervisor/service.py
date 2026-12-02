"""The supervisor: one session at a time, from Start to a durably saved recording.

Concurrency model: an asyncio loop owns all state. Blocking work (pactl, FFmpeg
process control, validation, finalisation, controller waits) runs in worker
threads via asyncio.to_thread. The stop-command detector signals from its own
thread through loop.call_soon_threadsafe.
"""

from __future__ import annotations

import asyncio
import logging
import re
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional

from app.common.config import Settings
from app.common.fsutil import is_session_id, new_session_id, resolve_under
from app.common.ipc import IPCError
from app.common.timeutil import utc_date, utc_iso
from app.control.detectors import StopDetector, make_scorer
from app.recorder.devices import DeviceReport, Pactl, PulseError, analyse, ensure_mic_routing
from app.recorder.ffmpeg import Recorder, ffmpeg_version
from app.recorder.finalise import finalise
from app.recorder.manifest import Manifest
from app.supervisor.state import (BUSY_STATES, IDLE_LIKE, NORMAL_STOPS, RECOVERY_HINTS, RESULT_STATES,
                                  STOP_REASONS, State, check_transition)
from app.supervisor.storage import disk_state
from app.supervisor.store import Store

log = logging.getLogger("voicerec.supervisor")
CLIENT_ID_RE = re.compile(r"^[A-Za-z0-9_-]{8,64}$")


class ArmError(Exception):
    def __init__(self, reason: str, detail: str):
        super().__init__(detail)
        self.reason = reason
        self.detail = detail


@dataclass
class ActiveSession:
    id: str
    dir: Path
    rel_dir: str
    manifest: Manifest
    started_monotonic: float
    recorder: Optional[Recorder] = None
    detector: Optional[StopDetector] = None
    report: Optional[DeviceReport] = None
    voice_requested: bool = False
    voice: Dict[str, Any] = field(default_factory=lambda: {
        "state": "not_started", "verified": False, "evidence": [], "capture_seen": False})
    capture_lost_at: Optional[float] = None
    ui_idle_since: Optional[float] = None
    control_lost_since: Optional[float] = None
    stop_armed_at: Optional[float] = None
    warnings: List[str] = field(default_factory=list)


class Supervisor:
    def __init__(self, settings: Settings, store: Store, controller, *, pactl: Optional[Pactl] = None,
                 input_format: str = "pulse", connect_timeout: float = 20.0,
                 require_viewer_streams: bool = True, tick: float = 1.0):
        self.s = settings
        self.store = store
        self.controller = controller
        self.pactl = pactl or Pactl(settings.pactl)
        self.input_format = input_format
        self.connect_timeout = connect_timeout
        self.require_viewer_streams = require_viewer_streams
        self.tick = tick
        self.state = State.IDLE
        self.state_since = utc_iso()
        self.lease: Optional[Dict[str, Any]] = None
        self.session: Optional[ActiveSession] = None
        self.last_result: Optional[Dict[str, Any]] = None
        self.last_error: Optional[Dict[str, Any]] = None
        self.connect_problems: List[str] = []
        self.recovering = False
        self.viewer_disconnected_at: Optional[float] = None
        self._stop_reason: Optional[str] = None
        self._lock = asyncio.Lock()
        self._task: Optional[asyncio.Task] = None
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self.ffmpeg_version = ffmpeg_version(settings.ffmpeg)
        Path(settings.recordings_dir).mkdir(parents=True, exist_ok=True)

    # -- state helpers ---------------------------------------------------------------
    def _transition(self, dst: State, note: Optional[str] = None) -> None:
        check_transition(self.state, dst)
        log.info("state %s -> %s%s", self.state.value, dst.value, f" ({note})" if note else "")
        self.store.event("state", self.session.id if self.session else None,
                         src=self.state.value, dst=dst.value, note=note)
        self.state = dst
        self.state_since = utc_iso()

    def _request_stop(self, reason: str) -> None:
        if self._stop_reason is None:
            self._stop_reason = reason
            self.store.event("stop_requested", self.session.id if self.session else None, reason=reason)

    # -- public operations (IPC) ------------------------------------------------------
    async def start(self, args: Dict[str, Any]) -> Dict[str, Any]:
        client_id = str(args.get("client_id", ""))
        owner = str(args.get("owner", ""))[:64]
        if not CLIENT_ID_RE.match(client_id):
            raise IPCError("bad_request", "client_id required")
        async with self._lock:
            if self.recovering:
                raise IPCError("recovering", "recovering previous sessions; try again shortly")
            if self.state in BUSY_STATES:
                if self.lease and self.lease["client_id"] == client_id:
                    return self.status()          # duplicate start: same session, no new recording
                raise IPCError("busy", "another client holds the active session")
            disk = await asyncio.to_thread(disk_state, self.s)
            if disk.level in ("reject", "stop"):
                raise IPCError("disk", disk.message or "insufficient disk space")
            now = time.monotonic()
            self.lease = {"client_id": client_id, "owner": owner, "acquired_utc": utc_iso(),
                          "last_heartbeat": now}
            self._stop_reason = None
            self.last_error = None
            self.connect_problems = []
            self.viewer_disconnected_at = None
            self._transition(State.CONNECTING)
            self._loop = asyncio.get_running_loop()
            self._task = asyncio.create_task(self._run(), name="session")
            return self.status()

    async def stop(self, args: Dict[str, Any]) -> Dict[str, Any]:
        reason = str(args.get("reason", "manual_stop"))
        if reason not in ("manual_stop", "voice_command", "shutdown"):
            reason = "manual_stop"
        if self.state in (State.CONNECTING, State.ARMING, State.ACTIVE):
            self._request_stop(reason)
        if args.get("wait") and self._task:
            try:
                await asyncio.wait_for(asyncio.shield(self._task), timeout=float(args.get("timeout", 300)))
            except asyncio.TimeoutError:
                pass
        return self.status()

    async def heartbeat(self, args: Dict[str, Any]) -> Dict[str, Any]:
        cid = str(args.get("client_id", ""))
        if self.lease and self.lease["client_id"] == cid:
            self.lease["last_heartbeat"] = time.monotonic()
        return {"state": self.state.value}

    async def viewer_event(self, args: Dict[str, Any]) -> Dict[str, Any]:
        event = args.get("event")
        if event == "disconnected":
            self.viewer_disconnected_at = time.monotonic()
        elif event == "connected":
            self.viewer_disconnected_at = None
        else:
            raise IPCError("bad_request", "event must be connected|disconnected")
        self.store.event("viewer", self.session.id if self.session else None, event=event)
        return {"state": self.state.value}

    async def ack(self, args: Dict[str, Any]) -> Dict[str, Any]:
        if self.state in RESULT_STATES:
            self._transition(State.IDLE, "acknowledged")
        return self.status()

    async def delete(self, args: Dict[str, Any]) -> Dict[str, Any]:
        sid = str(args.get("session_id", ""))
        if not is_session_id(sid):
            raise IPCError("bad_request", "invalid session id")
        if self.session and self.session.id == sid:
            raise IPCError("busy", "cannot delete the active session")
        row = self.store.session(sid)
        target: Optional[Path] = None
        if row:
            date, _, name = row["rel_dir"].partition("/")
            target = resolve_under(self.s.recordings_dir, date, name)
        else:
            for date_dir in self.s.recordings_dir.iterdir() if self.s.recordings_dir.exists() else []:
                cand = date_dir / sid
                if cand.is_dir():
                    target = resolve_under(self.s.recordings_dir, date_dir.name, sid)
                    break
        if target is None or not target.is_dir() or target.name != sid:
            raise IPCError("not_found", "no such session")
        await asyncio.to_thread(shutil.rmtree, target)
        try:
            target.parent.rmdir()  # remove empty date directory
        except OSError:
            pass
        self.store.delete_session(sid)
        self.store.event("session_deleted", sid)
        return {"deleted": sid}

    async def events(self, args: Dict[str, Any]) -> List[Dict[str, Any]]:
        return self.store.events(limit=min(int(args.get("limit", 50)), 500),
                                 session_id=args.get("session_id") if is_session_id(
                                     str(args.get("session_id", ""))) else None)

    async def devices(self, args: Dict[str, Any]) -> Dict[str, Any]:
        try:
            snap = await asyncio.to_thread(self.pactl.snapshot)
        except PulseError as exc:
            return {"error": str(exc)}
        return analyse(snap, self.s).to_dict()

    def status(self, args: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
        sess = None
        if self.session:
            ss = self.session
            sess = {"id": ss.id, "started_utc": ss.manifest.data.get("started_utc"),
                    "elapsed_s": round(time.monotonic() - ss.started_monotonic, 1),
                    "voice": {k: ss.voice[k] for k in ("state", "verified", "capture_seen")},
                    "stop_armed": ss.stop_armed_at is not None,
                    "detector": None if not ss.detector else ("ok" if ss.detector.alive else "failed"),
                    "warnings": ss.warnings[-5:]}
            if ss.recorder:
                t = ss.recorder.timing_summary()
                sess["recorder"] = {"user_s": t["user"]["received_s"], "assistant_s": t["assistant"]["received_s"],
                                    "gap_events": t["user"]["gap_events"] + t["assistant"]["gap_events"]}
        lease = None
        if self.lease:
            lease = {"client_id": self.lease["client_id"], "owner": self.lease["owner"],
                     "acquired_utc": self.lease["acquired_utc"],
                     "heartbeat_age_s": round(time.monotonic() - self.lease["last_heartbeat"], 1)}
        return {
            "state": self.state.value, "since": self.state_since, "recovering": self.recovering,
            "session": sess, "lease": lease, "last_result": self.last_result, "last_error": self.last_error,
            "connect_problems": self.connect_problems,
            "config": {"target": self.s.target, "g0_approved": self.s.g0_approved,
                       "control_mode": getattr(self.controller, "mode", "manual"),
                       "detector": self.s.detector, "stop_two_stage": self.s.stop_two_stage,
                       "hard_timeout_s": self.s.hard_timeout_seconds,
                       "disconnect_grace_s": self.s.disconnect_grace_seconds},
            "controller": self.controller.status(),
        }

    # -- session lifecycle -------------------------------------------------------------
    async def _run(self) -> None:
        reason: Optional[str] = None
        detail: Optional[str] = None
        try:
            report = await self._connect()
            if report is None:
                return
            await self._arm(report)
            reason = await self._active_loop()
        except ArmError as exc:
            reason, detail = exc.reason, exc.detail
            log.warning("arming failed: %s", exc.detail)
        except asyncio.CancelledError:
            reason = "shutdown"
            raise
        except Exception as exc:  # noqa: BLE001 - never lose a recording to a bug
            log.exception("session loop crashed")
            reason, detail = "recorder_failed", f"internal error: {type(exc).__name__}"
        finally:
            if self.session is not None:
                await asyncio.shield(self._shutdown(reason or self._stop_reason or "recorder_failed", detail))

    async def _connect(self) -> Optional[DeviceReport]:
        deadline = time.monotonic() + self.connect_timeout
        problems: List[str] = []
        while time.monotonic() < deadline:
            if self._stop_reason:
                self._transition(State.IDLE, "stopped while connecting")
                self.lease = None
                return None
            try:
                snap = await asyncio.to_thread(self.pactl.snapshot)
                report = analyse(snap, self.s)
                if report.mic_monitor:
                    actions = await asyncio.to_thread(ensure_mic_routing, self.pactl, self.s, report)
                    if actions:
                        self.store.event("routing", None, actions=actions)
                        report = analyse(await asyncio.to_thread(self.pactl.snapshot), self.s)
                problems = list(report.problems)
                if self.require_viewer_streams:
                    if not report.viewer_mic_forwarding:
                        problems.append("phone_mic_not_connected: the viewer is not forwarding the "
                                        "phone microphone (allow the microphone in Safari)")
                    if not report.viewer_audio_capture:
                        problems.append("phone_audio_not_connected: the viewer is not receiving audio")
                self.connect_problems = problems
                if not problems:
                    return report
            except PulseError as exc:
                problems = [f"sound_server_unavailable: {exc}"]
                self.connect_problems = problems
            await asyncio.sleep(1.0)
        self.last_error = {"reason": "arming_failed", "detail": "; ".join(problems)[:500],
                           "hint": RECOVERY_HINTS["arming_failed"], "at": utc_iso()}
        self.store.event("connect_failed", None, problems=problems)
        self._transition(State.ERROR, "connect failed")
        self.lease = None
        return None

    async def _arm(self, report: DeviceReport) -> None:
        sid = new_session_id()
        date = utc_date()
        sdir = Path(self.s.recordings_dir) / date / sid
        sdir.mkdir(parents=True, exist_ok=False)
        manifest = Manifest.create(sdir, sid, settings_summary=self.s.public_summary(),
                                   target=self.s.target, control_mode=getattr(self.controller, "mode", "manual"),
                                   g0_approved=self.s.g0_approved)
        self.session = ActiveSession(sid, sdir, f"{date}/{sid}", manifest, time.monotonic(), report=report)
        self.store.upsert_session(sid, f"{date}/{sid}", manifest.data["started_utc"], "arming")
        self._transition(State.ARMING)
        manifest.set_status("arming")
        manifest.update(sources={
            "user": {"name": report.mic_monitor, "sink": report.mic_sink,
                     "sample_spec": report.sample_specs.get(report.mic_monitor)},
            "assistant": {"name": report.assistant_monitor, "sink": report.assistant_sink,
                          "sample_spec": report.sample_specs.get(report.assistant_monitor)},
            "routing": report.to_dict()},
            versions={**manifest.data["versions"], "ffmpeg": self.ffmpeg_version})

        rec = Recorder(self.s, sdir, report.mic_monitor, report.assistant_monitor, self.input_format)
        self.session.recorder = rec
        await asyncio.to_thread(rec.start)
        manifest.update(recorder={"command": rec.command, "t0_epoch": rec.t0})
        problems = await asyncio.to_thread(rec.wait_ready, self.s.recorder_start_timeout)
        if problems:
            raise ArmError("arming_failed", "; ".join(problems))
        if self._stop_reason:
            raise ArmError(self._stop_reason, "stopped while arming")

        scorer = None
        if self.s.detector != "none":
            try:
                scorer = make_scorer(self.s)
            except RuntimeError as exc:
                raise ArmError("detector_failed", str(exc)) from exc
        if scorer is not None:
            det = StopDetector(self.s, scorer, self._on_detector_event, self.input_format)
            self.session.detector = det
            await asyncio.to_thread(det.start, report.mic_monitor)

        self.session.voice_requested = True
        result = await asyncio.to_thread(self.controller.start_voice, self.s.voice_start_timeout)
        self.session.voice["evidence"].extend(result.evidence)
        if not result.ok:
            reason = "provider_blocked" if (result.error or "").startswith("provider_blocked") else "arming_failed"
            raise ArmError(reason, f"voice start failed: {result.error}")
        self.session.voice["verified"] = result.verified
        self.session.voice["state"] = "active" if result.verified else "awaiting_owner"
        manifest.update(voice=dict(self.session.voice))
        self._transition(State.ACTIVE)
        manifest.set_status("active")
        self.store.upsert_session(sid, self.session.rel_dir, manifest.data["started_utc"], "active")

    def _on_detector_event(self, kind: str, _t: float) -> None:
        loop = self._loop
        if loop is None:
            return

        def apply():
            if not self.session:
                return
            if kind == "armed":
                self.session.stop_armed_at = time.monotonic()
                self.store.event("stop_armed", self.session.id)
            elif kind == "stop" and self.state in (State.ARMING, State.ACTIVE):
                self._request_stop("voice_command")

        loop.call_soon_threadsafe(apply)

    async def _active_loop(self) -> str:
        ss = self.session
        assert ss and ss.recorder
        last_devices = 0.0
        last_flush = 0.0
        grace = self.s.disconnect_grace_seconds
        while True:
            if self._stop_reason:
                return self._stop_reason
            now = time.monotonic()
            health = await asyncio.to_thread(ss.recorder.health)
            if not health.ok:
                ss.warnings.extend(health.problems)
                self._request_stop("recorder_failed")
                continue
            if ss.detector and not ss.detector.alive and "detector_failed" not in ss.warnings:
                ss.warnings.append("detector_failed")
                self.store.event("detector_failed", ss.id, error=ss.detector.error)
            if ss.stop_armed_at and now - ss.stop_armed_at > self.s.stop_confirm_window:
                ss.stop_armed_at = None

            if now - last_devices >= 2.0:
                last_devices = now
                reason = await self._check_devices(ss, now)
                if reason:
                    self._request_stop(reason)
                    continue
            reason = self._check_controller(ss, now)
            if reason:
                self._request_stop(reason)
                continue
            if now - ss.started_monotonic > self.s.hard_timeout_seconds:
                self._request_stop("hard_timeout")
                continue
            if self.s.heartbeat_required and self.lease and now - self.lease["last_heartbeat"] > grace:
                self._request_stop("client_disconnected")
                continue
            if self.viewer_disconnected_at and now - self.viewer_disconnected_at > grace:
                self._request_stop("viewer_disconnected")
                continue
            if now - last_flush >= self.s.manifest_flush_seconds:
                last_flush = now
                disk = await asyncio.to_thread(disk_state, self.s)
                if disk.level == "stop":
                    self._request_stop("disk_low")
                    continue
                ss.manifest.data["timing"] = ss.recorder.timing_summary()
                ss.manifest.data["gaps"] = ss.recorder.gap_events()
                ss.manifest.data["voice"] = dict(ss.voice)
                await asyncio.to_thread(ss.manifest.touch)
            await asyncio.sleep(self.tick)

    async def _check_devices(self, ss: ActiveSession, now: float) -> Optional[str]:
        try:
            report = analyse(await asyncio.to_thread(self.pactl.snapshot), self.s)
            actions = await asyncio.to_thread(ensure_mic_routing, self.pactl, self.s, report)
            if actions:
                self.store.event("routing", ss.id, actions=actions)
                ss.manifest.append("warnings", f"routing corrected: {'; '.join(actions)}")
                report = analyse(await asyncio.to_thread(self.pactl.snapshot), self.s)
        except PulseError as exc:
            ss.warnings.append(f"sound server check failed: {exc}")
            return None
        if report.cross_feed:
            ss.manifest.append("errors", "; ".join(report.problems))
            return "cross_feed_detected"
        if report.browser_on_mic:
            if not ss.voice["capture_seen"]:
                ss.voice["capture_seen"] = True
                ss.voice["evidence"].append("browser capturing phone microphone")
                if ss.voice["state"] == "awaiting_owner":
                    ss.voice["state"] = "active"
                self.store.event("voice_capture_seen", ss.id)
            ss.capture_lost_at = None
        elif ss.voice["capture_seen"]:
            ss.capture_lost_at = ss.capture_lost_at or now
            if getattr(self.controller, "mode", "manual") == "manual" and now - ss.capture_lost_at > 10.0:
                return "voice_ended_inferred"
        return None

    def _check_controller(self, ss: ActiveSession, now: float) -> Optional[str]:
        if getattr(self.controller, "mode", "manual") != "extension":
            return None
        st = self.controller.status()
        if not st.get("connected"):
            ss.control_lost_since = ss.control_lost_since or now
            if now - ss.control_lost_since > 10.0:
                return "control_lost"
            return None
        ss.control_lost_since = None
        if st.get("blocking"):
            ss.manifest.append("errors", f"provider blocking state: {st['blocking']}")
            return "provider_blocked"
        if st.get("ui_state") == "idle":
            ss.ui_idle_since = ss.ui_idle_since or now
            if now - ss.ui_idle_since > 2.0:
                return "voice_ended"
        else:
            ss.ui_idle_since = None
        return None

    async def _shutdown(self, reason: str, detail: Optional[str]) -> None:
        ss = self.session
        assert ss is not None
        if self.state in (State.ARMING, State.ACTIVE):
            self._transition(State.STOPPING, reason)
        ss.manifest.update(stop_reason=reason)
        ss.manifest.set_status("stopping", note=STOP_REASONS.get(reason, reason))

        voice_end = None
        if ss.voice_requested:
            voice_end = await asyncio.to_thread(self.controller.end_voice, self.s.voice_stop_timeout)
            ss.voice["end"] = voice_end.to_dict()
            if not voice_end.ok:
                ss.warnings.append(f"voice not confirmed ended: {voice_end.error}")
        if ss.detector:
            await asyncio.to_thread(ss.detector.stop)
        clean = False
        wall = None
        if ss.recorder:
            await asyncio.to_thread(ss.recorder.stop)
            clean = ss.recorder.clean_exit
            wall = ss.recorder.wallclock_elapsed_s
            ss.manifest.data["timing"] = ss.recorder.timing_summary()
            ss.manifest.data["gaps"] = ss.recorder.gap_events()
        ss.manifest.update(ended_utc=utc_iso(), voice=dict(ss.voice))

        self._transition(State.FINALISING)
        ss.manifest.set_status("finalising")
        res = await asyncio.to_thread(finalise, self.s, ss.dir, wallclock_elapsed_s=wall,
                                      recorder_clean_exit=clean)
        errors = ss.manifest.data.get("errors", []) + res.problems
        if detail:
            errors.append(detail)
        warnings = ss.manifest.data.get("warnings", []) + res.warnings + ss.warnings
        if res.integrity == "complete" and reason in NORMAL_STOPS:
            status, dst = "complete", State.SAVED
        elif res.final or any(c.get("valid") for c in res.chunks):
            status, dst = "partial", State.PARTIAL
        else:
            status, dst = "error", State.ERROR
        ss.manifest.update(chunks=res.chunks, final=res.final, listening=res.listening,
                           gaps=ss.manifest.data.get("gaps", []) + res.gaps, loss=res.loss,
                           errors=errors, warnings=warnings)
        ss.manifest.set_status(status, note=STOP_REASONS.get(reason, reason))
        self.store.upsert_session(ss.id, ss.rel_dir, ss.manifest.data["started_utc"], status,
                                  ended_utc=ss.manifest.data["ended_utc"], stop_reason=reason,
                                  duration_s=(res.final or {}).get("duration_s"),
                                  bytes=(res.final or {}).get("bytes"))
        self.store.event("session_result", ss.id, status=status, reason=reason)
        self.last_result = {
            "session_id": ss.id, "status": status, "stop_reason": reason,
            "stop_reason_text": STOP_REASONS.get(reason, reason),
            "hint": None if status == "complete" else RECOVERY_HINTS.get(reason),
            "duration_s": (res.final or {}).get("duration_s"),
            "voice_ended": None if voice_end is None else voice_end.ok,
            "voice_end_note": None if voice_end is None or voice_end.ok else voice_end.error,
            "problems": errors[-5:], "at": utc_iso(),
        }
        if dst is State.ERROR:
            self.last_error = {"reason": reason, "detail": "; ".join(errors)[:500],
                               "hint": RECOVERY_HINTS.get(reason), "at": utc_iso()}
        self._transition(dst, reason)
        self.session = None
        self.lease = None

    async def shutdown(self) -> None:
        if self._task and not self._task.done():
            self._request_stop("shutdown")
            try:
                await asyncio.wait_for(asyncio.shield(self._task), timeout=600)
            except asyncio.TimeoutError:
                log.error("finalisation did not finish before shutdown; recovery will run on restart")

