"""Finalisation with synthetic chunks (needs FFmpeg, no PulseAudio): T07/T08 aspects."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

from app.common.config import Settings
from app.recorder.finalise import finalise

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")


def make_chunks(sdir: Path, seconds: int = 20, seg: int = 5) -> None:
    (sdir / "chunks").mkdir(parents=True)
    subprocess.run([
        "ffmpeg", "-v", "error", "-f", "lavfi", "-i", f"sine=f=440:sample_rate=48000:duration={seconds}",
        "-f", "lavfi", "-i", f"sine=f=880:sample_rate=48000:duration={seconds}",
        "-filter_complex", "[0:a][1:a]join=inputs=2:channel_layout=stereo:map=0.0-FL|1.0-FR[o]",
        "-map", "[o]", "-c:a", "flac", "-sample_fmt", "s16", "-f", "segment", "-segment_time", str(seg),
        "-segment_format", "matroska", "-reset_timestamps", "0",
        "-segment_list", "chunks/segments.csv", "-segment_list_type", "csv", "chunks/%06d.mka",
    ], cwd=sdir, check=True)


def settings():
    return Settings(segment_seconds=5, listening_copy=True)


def test_clean_session_is_complete(tmp_path):
    make_chunks(tmp_path)
    res = finalise(settings(), tmp_path, wallclock_elapsed_s=20.0, recorder_clean_exit=True)
    assert res.integrity == "complete", res.problems
    assert res.final["samples"] == 20 * 48000
    assert res.final["channels"] == 2
    assert res.loss["within_tolerance"]
    assert (tmp_path / "conversation.flac").exists() and (tmp_path / "listening.opus").exists()
    assert not list(tmp_path.glob("*.partial"))
    # FFmpeg leaves an empty trailing segment when the stop lands on a boundary: skipped, not loss
    assert res.chunks[-1].get("empty") is True


def test_missing_middle_chunk_becomes_explicit_silence(tmp_path):
    make_chunks(tmp_path)
    (tmp_path / "chunks" / "000001.mka").unlink()
    res = finalise(settings(), tmp_path, wallclock_elapsed_s=20.0, recorder_clean_exit=True)
    assert res.integrity == "partial"
    assert res.gaps and res.gaps[0]["kind"] == "missing_chunk"
    assert abs(res.gaps[0]["duration_s"] - 5.0) < 0.15
    # timeline preserved: the master is still ~20 s long
    assert abs(res.final["samples"] / 48000 - 20.0) < 0.15


def test_truncated_open_segment_is_salvaged(tmp_path):
    make_chunks(tmp_path)
    (tmp_path / "chunks" / "000004.mka").unlink()           # the crash happened before segment 4
    last = tmp_path / "chunks" / "000003.mka"
    data = last.read_bytes()
    last.write_bytes(data[: len(data) // 2])                 # crash mid-write
    lines = (tmp_path / "chunks" / "segments.csv").read_text().splitlines()
    (tmp_path / "chunks" / "segments.csv").write_text("\n".join(lines[:3]) + "\n")  # never closed
    res = finalise(settings(), tmp_path, wallclock_elapsed_s=20.0, recorder_clean_exit=False)
    assert res.integrity == "partial"
    last_entry = res.chunks[-1]
    assert last_entry["closed"] is False
    assert res.final is not None
    recorded = res.final["samples"] / 48000
    assert 15.0 <= recorded < 20.0
    assert res.loss["unrecorded_s"] <= 5.0


def test_no_chunks_is_error(tmp_path):
    (tmp_path / "chunks").mkdir()
    res = finalise(settings(), tmp_path, wallclock_elapsed_s=3.0, recorder_clean_exit=False)
    assert res.integrity == "error" and res.final is None


def test_refinalise_after_space_failure_updates_manifest(tmp_path):
    from app.recorder.manifest import Manifest
    from app.recorder.refinalise import refinalise
    make_chunks(tmp_path)
    m = Manifest.create(tmp_path, "0b1c2d3e-4f50-4a61-8b72-9c8d7e6f5a4b", settings_summary={},
                        target="test", control_mode="manual", g0_approved=False)
    m.update(loss={"wallclock_elapsed_s": 20.0},
             errors=["insufficient_space_for_finalisation: chunks kept, master not written"])
    m.set_status("partial")
    out = refinalise(settings(), tmp_path)
    assert out["status"] == "partial"          # never upgraded to complete
    data = Manifest.load(tmp_path).data
    assert data["final"]["samples"] == 20 * 48000
    assert not any(e.startswith("insufficient_space") for e in data["errors"])
    assert data["refinalised"][0]["previous_errors"][0].startswith("insufficient_space")
    assert data["state_history"][-1]["note"] == "re-finalised"
    assert (tmp_path / "conversation.flac").exists()


def test_refinalise_refuses_active_session(tmp_path):
    from app.recorder.manifest import Manifest
    from app.recorder.refinalise import refinalise
    make_chunks(tmp_path)
    Manifest.create(tmp_path, "0b1c2d3e-4f50-4a61-8b72-9c8d7e6f5a4b", settings_summary={},
                    target="test", control_mode="manual", g0_approved=False).set_status("active")
    with pytest.raises(RuntimeError):
        refinalise(settings(), tmp_path)
