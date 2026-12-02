"""ffprobe/ffmpeg based checks: container metadata, full decode, sample counts, levels."""

from __future__ import annotations

import json
import math
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional, Sequence

from app.common.fsutil import sha256_file


@dataclass
class ProbeResult:
    ok: bool
    codec: Optional[str] = None
    sample_rate: Optional[int] = None
    channels: Optional[int] = None
    duration_s: Optional[float] = None
    start_s: Optional[float] = None
    error: Optional[str] = None


def probe(path: Path, ffprobe: str = "ffprobe") -> ProbeResult:
    cmd = [ffprobe, "-v", "error", "-show_entries",
           "format=duration,start_time:stream=codec_name,sample_rate,channels",
           "-select_streams", "a:0", "-of", "json", str(path)]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return ProbeResult(False, error=f"ffprobe failed: {type(exc).__name__}")
    if proc.returncode != 0:
        return ProbeResult(False, error=(proc.stderr.strip() or "ffprobe error")[:300])
    try:
        data = json.loads(proc.stdout or "{}")
    except json.JSONDecodeError:
        return ProbeResult(False, error="ffprobe returned invalid JSON")
    streams = data.get("streams") or []
    if not streams:
        return ProbeResult(False, error="no audio stream")
    st, fmt = streams[0], data.get("format") or {}

    def f(v):
        try:
            return float(v)
        except (TypeError, ValueError):
            return None

    return ProbeResult(True, codec=st.get("codec_name"),
                       sample_rate=int(st["sample_rate"]) if st.get("sample_rate") else None,
                       channels=st.get("channels"), duration_s=f(fmt.get("duration")),
                       start_s=f(fmt.get("start_time")))


@dataclass
class DecodeResult:
    ok: bool
    samples: int = 0                      # per channel
    channels: int = 0
    rms_db: List[Optional[float]] = field(default_factory=list)
    peak_db: List[Optional[float]] = field(default_factory=list)
    errors: List[str] = field(default_factory=list)

    def duration_s(self, sample_rate: int) -> float:
        return self.samples / float(sample_rate)


_CH = re.compile(r"\[info\] Channel: (\d+)")
_RMS = re.compile(r"\[info\] RMS level dB: (\S+)")
_PEAK = re.compile(r"\[info\] Peak level dB: (\S+)")
_NSAMP = re.compile(r"\[info\] Number of samples: (\d+)")


def _db(v: str) -> Optional[float]:
    try:
        x = float(v)
        return None if math.isinf(x) else x
    except ValueError:
        return None


def decode_check(path: Path, ffmpeg: str = "ffmpeg", tolerant: bool = False,
                 extra_input_args: Sequence[str] = ()) -> DecodeResult:
    """Decode the whole file; any decoder error marks it invalid (unless tolerant)."""
    cmd = [ffmpeg, "-nostdin", "-hide_banner", "-nostats", "-loglevel", "level+info"]
    if tolerant:
        cmd += ["-err_detect", "ignore_err"]
    cmd += [*extra_input_args, "-i", str(path), "-map", "0:a:0",
            "-af", "astats=measure_perchannel=RMS_level+Peak_level:measure_overall=Number_of_samples",
            "-f", "null", "-"]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
    except (OSError, subprocess.TimeoutExpired) as exc:
        return DecodeResult(False, errors=[f"decode failed: {type(exc).__name__}"])
    res = DecodeResult(proc.returncode == 0)
    current = None
    overall = False
    for line in proc.stderr.splitlines():
        if "[error]" in line or "[fatal]" in line:
            res.errors.append(line.strip()[:300])
            continue
        if "astats" not in line:
            continue
        if "Overall" in line:
            overall = True
            continue
        m = _CH.search(line)
        if m:
            current = int(m.group(1))
            overall = False
            res.channels = max(res.channels, current)
            continue
        m = _RMS.search(line)
        if m and current is not None and not overall:
            res.rms_db.append(_db(m.group(1)))
            continue
        m = _PEAK.search(line)
        if m and current is not None and not overall:
            res.peak_db.append(_db(m.group(1)))
            continue
        m = _NSAMP.search(line)
        if m and overall:
            res.samples = int(m.group(1))
    if proc.returncode != 0 and not res.errors:
        res.errors.append(f"ffmpeg exited {proc.returncode}")
    if res.errors and not tolerant:
        res.ok = False
    if res.samples == 0:
        res.ok = False
        res.errors.append("no decodable samples")
    return res


@dataclass
class FileCheck:
    ok: bool
    bytes: int
    sha256: Optional[str]
    probe: ProbeResult
    decode: Optional[DecodeResult]
    problems: List[str] = field(default_factory=list)

    def to_dict(self, sample_rate: int) -> Dict:
        d = self.decode
        return {
            "valid": self.ok,
            "bytes": self.bytes,
            "sha256": self.sha256,
            "codec": self.probe.codec,
            "channels": self.probe.channels,
            "sample_rate": self.probe.sample_rate,
            "container_duration_s": self.probe.duration_s,
            "start_s": self.probe.start_s,
            "samples": d.samples if d else None,
            "duration_s": round(d.duration_s(sample_rate), 6) if d else None,
            "rms_db": d.rms_db if d else None,
            "peak_db": d.peak_db if d else None,
            "problems": self.problems,
        }


def check_file(path: Path, sample_rate: int, channels: int = 2, ffmpeg: str = "ffmpeg",
               ffprobe: str = "ffprobe", tolerant: bool = False) -> FileCheck:
    path = Path(path)
    size = path.stat().st_size if path.exists() else 0
    problems: List[str] = []
    if size == 0:
        return FileCheck(False, 0, None, ProbeResult(False, error="empty"), None, ["empty file"])
    pr = probe(path, ffprobe)
    if not pr.ok:
        problems.append(f"probe: {pr.error}")
    else:
        if pr.channels != channels:
            problems.append(f"expected {channels} channels, found {pr.channels}")
        if pr.sample_rate != sample_rate:
            problems.append(f"expected {sample_rate} Hz, found {pr.sample_rate}")
    dr = decode_check(path, ffmpeg, tolerant=tolerant)
    if not dr.ok:
        problems.extend(f"decode: {e}" for e in dr.errors[:5])
    if dr.channels and dr.channels != channels:
        problems.append(f"decoded {dr.channels} channels")
    ok = not problems or (tolerant and dr.samples > 0 and pr.ok)
    return FileCheck(ok, size, sha256_file(path), pr, dr, problems)
