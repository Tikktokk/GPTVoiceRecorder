"""End-to-end synthetic sessions against a real PulseAudio server (G1/G3/G4 with synthetic media).

Topology mimics Selkies: phone mic -> sink "input", browser -> sink "output".
User channel carries 440 Hz, assistant channel 880 Hz. The stop command is a
1209+1633 Hz dual tone on the mic (tone detector).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import signal
import time
from pathlib import Path

import pytest

from tests.audio_check import channel_tone_share
from tests.pulse_harness import PulseHarness, have_pulse

pytestmark = [pytest.mark.integration,
              pytest.mark.skipif(not have_pulse(), reason="needs pulseaudio + ffmpeg")]


def make_settings(tmp_path: Path, **kw):
    from app.common.config import Settings
    base = dict(recordings_dir=tmp_path / "rec", state_dir=tmp_path / "state",
                ipc_socket=tmp_path / "sup.sock", segment_seconds=5, detector="tone",
                disconnect_grace_seconds=6.0, disk_warn_gb=0.02, disk_reject_gb=0.01,
                disk_stop_gb=0.005, hard_timeout_seconds=120, manifest_flush_seconds=1.0)
    base.update(kw)
    return Settings(**base).validate()


@contextlib.contextmanager
def pulse_env(**kw):
    with PulseHarness(**kw) as h:
        old = dict(os.environ)
        os.environ.update(h.env)
        try:
            yield h
        finally:
            os.environ.clear()
            os.environ.update(old)


@pytest.fixture
def pulse():
    with pulse_env() as h:
        yield h


def start_viewer_and_browser(h: PulseHarness):
    h.play_tone("input", 440, "pcmflux")          # phone mic forwarded by Selkies
    h.record_as("output.monitor", "pcmflux")      # Selkies streaming output to the phone
    h.play_tone("output", 880, "Chromium")        # assistant audio


async def heartbeat_until(sup, client_id, stop_event):
    while not stop_event.is_set():
        await sup.heartbeat({"client_id": client_id})
        await asyncio.sleep(1)


async def wait_state(sup, states, timeout):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if sup.state.value in states:
            return sup.state.value
        await asyncio.sleep(0.2)
    raise AssertionError(f"state {sup.state.value} not in {states} after {timeout}s: {sup.status()}")


def run(coro):
    return asyncio.run(coro)


def test_voice_command_session_is_complete_and_isolated(pulse, tmp_path):
    from app.control.controllers import ManualController
    from app.supervisor.service import Supervisor
    from app.supervisor.store import Store

    s = make_settings(tmp_path)

    async def scenario():
        start_viewer_and_browser(pulse)
        sup = Supervisor(s, Store(s.state_dir / "db.sqlite3"), ManualController())
        hb_stop = asyncio.Event()
        hb = asyncio.create_task(heartbeat_until(sup, "client-aaaaaaaa", hb_stop))
        st = await sup.start({"client_id": "client-aaaaaaaa"})
        assert st["state"] == "CONNECTING"
        # duplicate start from the same client does not create a second recording
        st2 = await sup.start({"client_id": "client-aaaaaaaa"})
        assert st2["state"] in ("CONNECTING", "ARMING", "ACTIVE")
        # a different client is refused while busy
        from app.common.ipc import IPCError
        with pytest.raises(IPCError):
            await sup.start({"client_id": "client-bbbbbbbb"})
        await wait_state(sup, {"ACTIVE"}, 20)
        assert sup.status()["session"]["voice"]["state"] == "awaiting_owner"
        # The owner starts Voice: the browser captures the stable mic alias.
        pulse.record_as("voicerec_mic", "Chromium")
        await asyncio.sleep(9)
        assert sup.status()["session"]["voice"]["capture_seen"] is True
        # Spoken stop command stand-in.
        pulse.play_tone("input", 1209, "pcmflux-cmd", duration=1.0, amplitude=0.4,
                        extra_filter="")
        pulse.play_tone("input", 1633, "pcmflux-cmd2", duration=1.0, amplitude=0.4)
        await wait_state(sup, {"SAVED", "PARTIAL", "ERROR"}, 40)
        hb_stop.set()
        await hb
        return sup

    sup = run(scenario())
    res = sup.last_result
    assert res["stop_reason"] == "voice_command", res
    assert res["status"] == "complete", res
    sid = res["session_id"]
    sdir = next((s.recordings_dir).glob(f"*/{sid}"))
    manifest = json.loads((sdir / "manifest.json").read_text())
    assert manifest["status"] == "complete"
    assert manifest["final"]["channels"] == 2
    assert manifest["final"]["sample_rate"] == 48000
    assert manifest["final"]["samples"] == manifest["final"]["expected_samples"]
    assert manifest["loss"]["within_tolerance"] is True
    assert all(c["valid"] for c in manifest["chunks"])
    assert manifest["listening"]["codec"] == "opus"
    assert (sdir / "conversation.flac").exists()
    # Channel isolation: left = 440 Hz only, right = 880 Hz only (no digital cross-feed).
    left, right = channel_tone_share(str(sdir / "conversation.flac"), 6.0, 2.0, [440.0, 880.0])
    assert left[440.0] > 0.8 and left[880.0] < 0.01, left
    assert right[880.0] > 0.8 and right[440.0] < 0.01, right
    # Routing guard moved the default source into the mic family.
    assert manifest["sources"]["user"]["name"] == "input.monitor"
    assert manifest["sources"]["assistant"]["name"] == "output.monitor"


def test_disconnect_grace_saves_partial(pulse, tmp_path):
    from app.control.controllers import ManualController
    from app.supervisor.service import Supervisor
    from app.supervisor.store import Store

    s = make_settings(tmp_path, detector="none", disconnect_grace_seconds=3.0)

    async def scenario():
        start_viewer_and_browser(pulse)
        sup = Supervisor(s, Store(s.state_dir / "db.sqlite3"), ManualController())
        await sup.start({"client_id": "client-cccccccc"})
        # no heartbeats -> client_disconnected once the grace has expired
        await wait_state(sup, {"SAVED", "PARTIAL", "ERROR"}, 40)
        return sup

    sup = run(scenario())
    assert sup.last_result["stop_reason"] == "client_disconnected"
    assert sup.last_result["status"] == "partial"


def test_recorder_kill_detected_and_closed_chunks_kept(pulse, tmp_path):
    from app.control.controllers import ManualController
    from app.supervisor.service import Supervisor
    from app.supervisor.store import Store

    s = make_settings(tmp_path, detector="none", heartbeat_required=False)

    async def scenario():
        start_viewer_and_browser(pulse)
        sup = Supervisor(s, Store(s.state_dir / "db.sqlite3"), ManualController())
        await sup.start({"client_id": "client-dddddddd"})
        await wait_state(sup, {"ACTIVE"}, 20)
        await asyncio.sleep(12)
        os.kill(sup.session.recorder.proc.pid, signal.SIGKILL)   # forced recorder death
        await wait_state(sup, {"SAVED", "PARTIAL", "ERROR"}, 40)
        return sup

    sup = run(scenario())
    res = sup.last_result
    assert res["stop_reason"] == "recorder_failed"
    assert res["status"] == "partial"
    sdir = next(s.recordings_dir.glob(f"*/{res['session_id']}"))
    m = json.loads((sdir / "manifest.json").read_text())
    closed = [c for c in m["chunks"] if c["closed"]]
    assert len(closed) >= 2 and all(c["valid"] for c in closed)
    assert m["final"] is not None  # recovered audio assembled from closed (and salvaged) chunks
    assert m["loss"]["unrecorded_s"] <= 15 + 2.5, m["loss"]  # spec target: <= one segment + buffering


def test_cross_feed_is_corrected_or_stops(pulse, tmp_path):
    """A browser capture on output.monitor (the boot default) must never persist."""
    from app.common.config import Settings
    from app.recorder.devices import Pactl, analyse, ensure_mic_routing

    s = make_settings(tmp_path)
    start_viewer_and_browser(pulse)
    pulse.record_as("output.monitor", "Chromium")     # the hazard
    time.sleep(0.5)
    report = analyse(Pactl().snapshot(), s)
    assert report.cross_feed
    actions = ensure_mic_routing(Pactl(), s, report)
    assert any("pinned browser capture" in a for a in actions)
    after = analyse(Pactl().snapshot(), s)
    assert not after.cross_feed and after.browser_on_mic, after.to_dict()


def test_viewer_capture_survives_automatic_default_switch(tmp_path):
    """Regression (found on the real container): with no *configured* default source,
    loading the stable alias makes it PulseAudio's automatic default immediately, and the
    viewer's capture of the assistant output follows it - the phone would hear itself and
    stop hearing the assistant. Routing must put the viewer capture back."""
    from app.recorder.devices import Pactl, analyse, ensure_mic_routing

    with pulse_env(configure_default_source=False) as h:
        s = make_settings(tmp_path)
        start_viewer_and_browser(h)
        time.sleep(0.5)
        report = analyse(Pactl().snapshot(), s)
        assert report.viewer_audio_capture
        actions = ensure_mic_routing(Pactl(), s, report)
        after = analyse(Pactl().snapshot(), s)
        assert after.viewer_audio_capture and not after.viewer_capture_misplaced, (actions, after.to_dict())
        assert after.default_source == s.stable_mic_alias
