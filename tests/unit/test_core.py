"""Unit tests: config gating, paths, state machine, timing audit, detectors, device analysis."""

from __future__ import annotations

import array
import copy
import json
import math
from pathlib import Path

import pytest

from app.common.config import ConfigError, Settings
from app.common.fsutil import atomic_write_json, is_session_id, new_session_id, read_json, resolve_under
from app.control.detectors import FRAME_SAMPLES, ToneScorer, TwoStageTrigger
from app.recorder.devices import PulseSnapshot, analyse
from app.recorder.timing import ChannelTimeline
from app.supervisor.state import State, TransitionError, check_transition
from app.supervisor.storage import disk_state, projected_bytes

FIX = Path(__file__).resolve().parents[1] / "fixtures" / "pactl"


# --- config / G0 gate ----------------------------------------------------------------
def test_chatgpt_target_requires_g0():
    with pytest.raises(ConfigError, match="G0"):
        Settings(target="chatgpt", g0_approved=False).validate()
    Settings(target="chatgpt", g0_approved=True).validate()


def test_default_target_is_test_and_valid():
    s = Settings().validate()
    assert s.target == "test" and not s.g0_approved


@pytest.mark.parametrize("kw", [dict(control_mode="cdp"), dict(detector="whisper"),
                                dict(mic_sink="output", assistant_sink="output"),
                                dict(disk_stop_gb=10), dict(segment_seconds=1),
                                dict(assistant_sink="bad name;rm")])
def test_invalid_settings_rejected(kw):
    with pytest.raises(ConfigError):
        Settings(**kw).validate()


# --- paths ---------------------------------------------------------------------------
def test_resolve_under_blocks_traversal(tmp_path):
    (tmp_path / "a").mkdir()
    assert resolve_under(tmp_path, "a") == (tmp_path / "a").resolve()
    for bad in ("..", "../x", "/etc/passwd", "a/../../x", "", "a//b", "x\x00"):
        with pytest.raises(ValueError):
            resolve_under(tmp_path, bad)
    (tmp_path / "link").symlink_to("/etc")
    with pytest.raises(ValueError):
        resolve_under(tmp_path, "link")


def test_session_ids():
    sid = new_session_id()
    assert is_session_id(sid)
    assert not is_session_id(sid.upper())
    assert not is_session_id("../" + sid)
    assert not is_session_id("not-a-uuid")


def test_atomic_write_roundtrip(tmp_path):
    p = tmp_path / "m.json"
    atomic_write_json(p, {"a": 1})
    atomic_write_json(p, {"a": 2})
    assert read_json(p) == {"a": 2}
    assert [x.name for x in tmp_path.iterdir()] == ["m.json"]  # no temp files left


# --- state machine -------------------------------------------------------------------
def test_state_machine_happy_path_and_illegal():
    path = [State.IDLE, State.CONNECTING, State.ARMING, State.ACTIVE, State.STOPPING,
            State.FINALISING, State.SAVED, State.IDLE]
    for a, b in zip(path, path[1:]):
        check_transition(a, b)
    with pytest.raises(TransitionError):
        check_transition(State.IDLE, State.ACTIVE)
    with pytest.raises(TransitionError):
        check_transition(State.ACTIVE, State.SAVED)  # must stop and finalise first


# --- disk policy ---------------------------------------------------------------------
def test_disk_policy_levels(tmp_path):
    s = Settings(recordings_dir=tmp_path, disk_warn_gb=1e6, disk_reject_gb=1e5, disk_stop_gb=1e4)
    assert disk_state(s).level == "stop"
    s = Settings(recordings_dir=tmp_path, disk_warn_gb=0.002, disk_reject_gb=0.001,
                 disk_stop_gb=0.0005, hard_timeout_seconds=60)
    assert disk_state(s).level in ("ok", "warn")
    # 2 h at 48 kHz stereo s16 = 1.3824 GB of PCM, doubled for finalisation
    assert projected_bytes(Settings()) == 2 * 2 * 691_200_000


# --- timing audit --------------------------------------------------------------------
def feed(tl: ChannelTimeline, start_s: float, seconds: float, frame=960, jump_at=None, jump_s=0.0):
    pts = int(start_s * 48000)
    t = 0.0
    jumped = False
    while t < seconds:
        if jump_at is not None and not jumped and t >= jump_at:
            pts += int(jump_s * 48000)
            jumped = True
        tl.feed_packet(pts, frame, t)
        pts += frame
        t += frame / 48000


def test_timeline_reports_gap_after_settling():
    tl = ChannelTimeline("user", 48000)
    feed(tl, 0.3, 10.0, jump_at=5.0, jump_s=0.25)
    assert tl.settled
    assert len(tl.gaps) == 1
    g = tl.gaps[0]
    assert g.kind == "gap" and abs(g.duration_s - 0.25) < 0.03 and 4.8 < g.at_s < 5.6
    assert abs(tl.summary()["inserted_silence_estimate_s"] - 0.25) < 0.03


def test_timeline_ignores_small_jitter_and_startup():
    tl = ChannelTimeline("assistant", 48000)
    # startup: wild timestamps in the first second are absorbed, not reported
    tl.feed_packet(0, 123, 0.0)
    tl.feed_packet(9000, 64, 0.01)
    tl.feed_packet(20000, 900, 0.02)
    feed(tl, 1.0, 8.0)
    assert tl.gaps == []
    assert tl.summary()["inserted_silence_estimate_s"] == 0.0


def test_timeline_startup_convergence_is_alignment_not_gap():
    tl = ChannelTimeline("assistant", 48000)
    # timestamps still drift forward by 0.2 s between 1.5 s and 2.5 s (seen under load)
    feed(tl, 0.0, 2.0)
    feed_from = tl.end_pts_s
    pts = int(feed_from * 48000) + int(0.2 * 48000)
    t = 2.0
    while t < 10.0:
        tl.feed_packet(pts, 960, t)
        pts += 960
        t += 0.02
    assert tl.gaps == []
    assert abs(tl.summary()["startup_alignment_s"] - 0.2) < 0.03


def test_framecrc_tail_concurrent_polls_feed_each_packet_once(tmp_path):
    import threading
    from app.recorder.timing import FramecrcTail
    path = tmp_path / "mic.framecrc"
    tl = ChannelTimeline("user", 48000)
    tail = FramecrcTail(path, tl)
    with open(path, "w") as fh:
        fh.write("#tb 0: 1/48000\n")
    stop = threading.Event()

    def poller():
        while not stop.is_set():
            tail.poll()

    threads = [threading.Thread(target=poller) for _ in range(4)]
    for th in threads:
        th.start()
    with open(path, "a") as fh:
        for i in range(3000):
            fh.write(f"0, {i * 960}, {i * 960}, 960, 1920, 0x0\n")
            if i % 50 == 0:
                fh.flush()
    stop.set()
    for th in threads:
        th.join()
    tail.poll()
    assert tl.packets == 3000
    assert tl.gaps == []


def test_timeline_stall():
    tl = ChannelTimeline("user", 48000)
    feed(tl, 0.0, 2.0)
    assert not tl.stalled(2.5, 5.0)
    assert tl.stalled(10.0, 5.0)


# --- detectors -----------------------------------------------------------------------
def test_single_stage_trigger_and_refractory():
    t = TwoStageTrigger(False, 4.0, 2.0)
    assert t.hit(10.0) == "fire"
    assert t.hit(10.5) == "ignored"


def test_two_stage_trigger():
    t = TwoStageTrigger(True, 4.0, 2.0)
    assert t.hit(0.0) == "armed"
    assert t.hit(0.3) == "ignored"      # same utterance
    assert t.hit(2.0) == "fire"
    t = TwoStageTrigger(True, 4.0, 2.0)
    assert t.hit(0.0) == "armed"
    assert t.expire(5.0)
    assert t.hit(7.0) == "armed"        # window expired: starts over


def frame(t0, comps, sr=16000):
    return array.array("h", [int(sum(a * 32767 * math.sin(2 * math.pi * f * (t0 + i) / sr) for f, a in comps))
                             for i in range(FRAME_SAMPLES)]).tobytes()


def test_tone_scorer_needs_sustained_dual_tone():
    sc = ToneScorer([1209.0, 1633.0], 0.4)
    voice_like = [(220, 0.2), (440, 0.1), (660, 0.05)]
    assert not any(sc.score(frame(i * FRAME_SAMPLES, voice_like)) for i in range(20))
    one_tone = [(1209, 0.2)]
    assert not any(sc.score(frame(i * FRAME_SAMPLES, one_tone)) for i in range(20))
    dual = [(440, 0.06), (1209, 0.05), (1633, 0.05)]
    hits = [sc.score(frame(i * FRAME_SAMPLES, dual)) for i in range(6)]
    assert hits.index(True) == 4        # 5 x 80 ms frames >= 0.4 s


# --- device analysis on real pactl output (pinned LinuxServer image) ---------------------
def snapshot(mutate=None) -> PulseSnapshot:
    data = {n: json.loads((FIX / f"{n}.json").read_text())
            for n in ("info", "sinks", "sources", "sink-inputs", "source-outputs")}
    modules = []
    for line in (FIX / "modules.txt").read_text().splitlines():
        p = line.split("\t")
        modules.append((int(p[0]), p[1], p[2] if len(p) > 2 else ""))
    if mutate:
        mutate(data, modules)
    return PulseSnapshot(data["info"], data["sinks"], data["sources"], data["sink-inputs"],
                         data["source-outputs"], modules)


def test_real_topology_discovered():
    r = analyse(snapshot(), Settings())
    assert r.ok, r.problems
    assert (r.mic_sink, r.mic_monitor) == ("input", "input.monitor")
    assert (r.assistant_sink, r.assistant_monitor) == ("output", "output.monitor")
    assert r.viewer_audio_capture and r.viewer_mic_forwarding
    # boot hazard is flagged: default source is the assistant monitor
    assert r.default_source == "output.monitor"
    assert any(w.startswith("default_source_outside_mic") for w in r.warnings)


def _add_browser_capture(source_index):
    def mutate(data, modules):
        so = copy.deepcopy(data["source-outputs"][0])
        so["index"] = 99
        so["source"] = source_index
        so["properties"]["application.name"] = "Chromium"
        data["source-outputs"].append(so)
    return mutate


def test_browser_on_assistant_monitor_is_cross_feed():
    out_idx = next(s["index"] for s in snapshot().sources if s["name"] == "output.monitor")
    r = analyse(snapshot(_add_browser_capture(out_idx)), Settings())
    assert r.cross_feed and not r.browser_on_mic


def test_browser_on_mic_family_via_remap_is_ok():
    def mutate(data, modules):
        remap = copy.deepcopy(data["sources"][0])
        remap.update(index=7, name="SelkiesVirtualMic", monitor_source="",
                     properties={"device.master_device": "input.monitor", "device.class": "filter"})
        data["sources"].append(remap)
        _add_browser_capture(7)(data, modules)
    r = analyse(snapshot(mutate), Settings())
    assert r.ok and r.browser_on_mic and "SelkiesVirtualMic" in r.mic_family


def test_loopback_from_assistant_into_mic_is_cross_feed():
    def mutate(data, modules):
        modules.append((40, "module-loopback", "source=output.monitor sink=input latency_msec=20"))
    assert analyse(snapshot(mutate), Settings()).cross_feed


def test_missing_mic_sink_is_reported_not_guessed():
    def mutate(data, modules):
        data["sinks"] = [s for s in data["sinks"] if s["name"] != "input"]
    r = analyse(snapshot(mutate), Settings())
    assert not r.ok and r.problems[0].startswith("mic_sink_missing")


def test_own_recorder_stream_moved_is_a_problem():
    out_idx = next(s["index"] for s in snapshot().sources if s["name"] == "output.monitor")

    def mutate(data, modules):
        so = copy.deepcopy(data["source-outputs"][0])
        so.update(index=55, source=out_idx)
        so["properties"]["application.name"] = "voicerec-recorder-mic"
        data["source-outputs"].append(so)
    r = analyse(snapshot(mutate), Settings())
    assert any(p.startswith("recorder_input_moved") for p in r.problems)
