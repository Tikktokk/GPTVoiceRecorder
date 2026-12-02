"""Finalisation: validate chunks, salvage, rebuild the timeline, write the master.

Never conceals missing audio: a missing or undecodable chunk becomes an explicit
silence block plus a gap event in the manifest, and the session cannot be
"complete". Chunks are kept until the owner's backup policy says otherwise.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional

from app.common.config import Settings
from app.common.fsutil import fsync_dir, sha256_file
from app.recorder.ffmpeg import CHUNK_DIR, read_segment_list
from app.recorder.validate import check_file, decode_check

FINAL_NAME = "conversation.flac"
LISTENING_NAME = "listening.opus"
CHUNK_RE = re.compile(r"^(\d{6})\.mka$")
CONTINUITY_TOLERANCE_S = 0.05
TIMELINE_TOLERANCE_S = 1.0


@dataclass
class FinaliseResult:
    integrity: str                       # "complete" | "partial" | "error"
    chunks: List[dict] = field(default_factory=list)
    gaps: List[dict] = field(default_factory=list)
    final: Optional[dict] = None
    listening: Optional[dict] = None
    loss: dict = field(default_factory=dict)
    problems: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)


def _run(cmd: List[str], cwd: Path, timeout: int = 3600) -> subprocess.CompletedProcess:
    return subprocess.run(cmd, cwd=str(cwd), capture_output=True, text=True, timeout=timeout)


def _salvage(settings: Settings, session_dir: Path, rel: str) -> Optional[str]:
    """Re-encode the decodable part of an unfinalised segment into a clean file."""
    out_rel = rel.replace(".mka", ".salvaged.mka")
    out = session_dir / out_rel
    proc = _run([settings.ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
                 "-err_detect", "ignore_err", "-i", rel, "-map", "0:a:0",
                 "-c:a", "flac", "-sample_fmt", "s16", "-f", "matroska", out_rel], session_dir, 600)
    if out.exists() and out.stat().st_size > 0:
        return out_rel
    if proc.returncode != 0 and out.exists():
        out.unlink()
    return None


def _silence(settings: Settings, session_dir: Path, rel: str, samples: int) -> bool:
    sr = settings.sample_rate
    proc = _run([settings.ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
                 "-f", "lavfi", "-i", f"anullsrc=channel_layout=stereo:sample_rate={sr}",
                 "-af", f"atrim=end_sample={samples}", "-c:a", "flac", "-sample_fmt", "s16",
                 "-f", "matroska", rel], session_dir, 600)
    return proc.returncode == 0


def _free_bytes(path: Path) -> int:
    return shutil.disk_usage(path).free


def finalise(settings: Settings, session_dir: Path, *, wallclock_elapsed_s: Optional[float],
             recorder_clean_exit: bool) -> FinaliseResult:
    session_dir = Path(session_dir)
    sr = settings.sample_rate
    res = FinaliseResult(integrity="error")
    seglist = {e["file"]: e for e in read_segment_list(session_dir)}
    closed = set(seglist)
    chunk_dir = session_dir / CHUNK_DIR
    names = sorted(n for n in (os.listdir(chunk_dir) if chunk_dir.exists() else []) if CHUNK_RE.match(n))

    usable: List[dict] = []
    for name in names:
        rel = f"{CHUNK_DIR}/{name}"
        idx = int(CHUNK_RE.match(name).group(1))
        is_closed = rel in closed
        listed = seglist.get(rel)
        if listed and listed["end_s"] - listed["start_s"] < 0.001:
            # The segment muxer opens one more (empty) segment when the stop lands on a
            # boundary; it holds no audio, so it is recorded and skipped, not treated as loss.
            res.chunks.append({"index": idx, "file": rel, "closed": True, "salvaged": False,
                               "valid": False, "empty": True, "samples": 0})
            continue
        chk = check_file(session_dir / rel, sr, 2, settings.ffmpeg, settings.ffprobe)
        entry = {"index": idx, "file": rel, "closed": is_closed, "salvaged": False, **chk.to_dict(sr)}
        if not chk.ok:
            salvaged = _salvage(settings, session_dir, rel)
            if salvaged:
                schk = check_file(session_dir / salvaged, sr, 2, settings.ffmpeg, settings.ffprobe)
                if schk.ok:
                    entry = {"index": idx, "file": salvaged, "closed": is_closed, "salvaged": True,
                             "original_file": rel, "original_problems": chk.problems, **schk.to_dict(sr)}
                    # A salvaged segment has no trustworthy container start; place it by order.
                    entry["start_s"] = None
                    res.warnings.append(f"chunk {idx}: salvaged decodable audio from damaged segment")
            if not entry["valid"]:
                res.problems.append(f"chunk {idx}: unusable ({'; '.join(chk.problems)[:200]})")
        elif not is_closed:
            res.warnings.append(f"chunk {idx}: segment was not closed by the recorder but decodes cleanly")
        res.chunks.append(entry)
        if entry["valid"]:
            usable.append(entry)

    if not usable:
        res.problems.append("no usable audio chunks")
        res.loss = {"recorded_s": 0.0, "wallclock_elapsed_s": wallclock_elapsed_s}
        return res

    # Timeline rebuild with explicit silence for missing media.
    plan: List[str] = []
    gap_files: List[Path] = []
    position = 0.0
    total_samples = 0
    for entry in usable:
        start = entry.get("start_s")
        if start is not None and start - position > CONTINUITY_TOLERANCE_S:
            missing = start - position
            n = int(round(missing * sr))
            rel = f"{CHUNK_DIR}/gap_{entry['index']:06d}.mka"
            if _silence(settings, session_dir, rel, n):
                plan.append(rel)
                gap_files.append(session_dir / rel)
                total_samples += n
                position += n / sr
                res.gaps.append({"channel": "both", "at_s": round(start - missing, 3),
                                 "duration_s": round(missing, 3), "kind": "missing_chunk"})
            else:
                res.problems.append("could not generate silence for missing media")
        plan.append(entry["file"])
        total_samples += entry["samples"]
        position += entry["samples"] / sr

    # Space check: the master is at most about the size of the chunks.
    need = sum(c["bytes"] for c in usable) * 1.2 + 50_000_000
    if _free_bytes(session_dir) < need:
        res.problems.append("insufficient_space_for_finalisation: chunks kept, master not written")
        res.integrity = "partial"
        _record_loss(res, total_samples, sr, wallclock_elapsed_s)
        return res

    concat = session_dir / "concat.txt"
    concat.write_text("".join(f"file '{p}'\n" for p in plan))
    tmp = session_dir / (FINAL_NAME + ".partial")
    proc = _run([settings.ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
                 "-f", "concat", "-safe", "0", "-i", concat.name, "-map", "0:a:0",
                 "-c:a", "flac", "-sample_fmt", "s16", "-compression_level", "8",
                 "-f", "flac", tmp.name], session_dir)
    if proc.returncode != 0 or not tmp.exists():
        res.problems.append(f"master encode failed: {proc.stderr.strip()[:300]}")
        res.integrity = "partial"
        _record_loss(res, total_samples, sr, wallclock_elapsed_s)
        return res

    fchk = check_file(tmp, sr, 2, settings.ffmpeg, settings.ffprobe)
    final = fchk.to_dict(sr)
    final["file"] = FINAL_NAME
    final["expected_samples"] = total_samples
    if not fchk.ok:
        res.problems.append("master failed validation: " + "; ".join(fchk.problems)[:300])
    elif fchk.decode and fchk.decode.samples != total_samples:
        res.problems.append(f"master sample count {fchk.decode.samples} != chunks {total_samples}")
    else:
        with open(tmp, "rb") as fh:
            os.fsync(fh.fileno())
        os.replace(tmp, session_dir / FINAL_NAME)
        fsync_dir(session_dir)
        res.final = final
    for g in gap_files:
        # Gap fillers are reproducible from the manifest; keep the timeline in the master only.
        try:
            g.unlink()
        except FileNotFoundError:
            pass
    concat.unlink(missing_ok=True)
    tmp.unlink(missing_ok=True)

    _record_loss(res, total_samples, sr, wallclock_elapsed_s)

    if res.final and settings.listening_copy:
        res.listening = _listening_copy(settings, session_dir)
        if res.listening is None:
            res.warnings.append("listening copy could not be created")

    if res.final is None:
        res.integrity = "partial"
    elif res.problems or res.gaps or not recorder_clean_exit or not res.loss.get("within_tolerance", False):
        res.integrity = "partial"
        if not recorder_clean_exit:
            res.problems.append("recorder did not stop cleanly; the open segment may be incomplete")
        if not res.loss.get("within_tolerance", False):
            res.problems.append("recorded duration differs from wallclock by more than "
                                f"{TIMELINE_TOLERANCE_S} s")
    else:
        res.integrity = "complete"
    return res


def _record_loss(res: FinaliseResult, samples: int, sr: int, wall: Optional[float]) -> None:
    recorded = samples / float(sr)
    res.loss = {"recorded_s": round(recorded, 3), "wallclock_elapsed_s": round(wall, 3) if wall else None}
    if wall is not None:
        diff = wall - recorded
        res.loss["unrecorded_s"] = round(diff, 3)
        res.loss["within_tolerance"] = abs(diff) <= TIMELINE_TOLERANCE_S


def _listening_copy(settings: Settings, session_dir: Path) -> Optional[dict]:
    tmp = session_dir / (LISTENING_NAME + ".partial")
    proc = _run([settings.ffmpeg, "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
                 "-i", FINAL_NAME, "-af", "pan=mono|c0=0.5*c0+0.5*c1",
                 "-c:a", "libopus", "-b:a", settings.listening_bitrate, "-f", "ogg", tmp.name],
                session_dir)
    if proc.returncode != 0 or not tmp.exists():
        tmp.unlink(missing_ok=True)
        return None
    dec = decode_check(tmp, settings.ffmpeg)
    if not dec.ok:
        tmp.unlink(missing_ok=True)
        return None
    os.replace(tmp, session_dir / LISTENING_NAME)
    fsync_dir(session_dir)
    path = session_dir / LISTENING_NAME
    return {"file": LISTENING_NAME, "bytes": path.stat().st_size, "sha256": sha256_file(path),
            "duration_s": round(dec.samples / 48000.0, 3), "channels": 1, "codec": "opus",
            "bitrate": settings.listening_bitrate, "derived_from": FINAL_NAME}
