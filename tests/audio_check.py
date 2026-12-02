"""Decode a window of a stereo file and measure per-channel tone power (test helper)."""

from __future__ import annotations

import array
import subprocess
from typing import Dict, List

from app.control.detectors import goertzel_power


def channel_tone_share(path: str, start: float, dur: float, freqs: List[float],
                       rate: int = 48000) -> List[Dict[float, float]]:
    raw = subprocess.run(["ffmpeg", "-v", "error", "-ss", str(start), "-t", str(dur), "-i", path,
                          "-f", "s16le", "-ac", "2", "-ar", str(rate), "pipe:1"],
                         capture_output=True, check=True).stdout
    pcm = array.array("h")
    pcm.frombytes(raw[: len(raw) - len(raw) % 4])
    out = []
    for ch in (0, 1):
        x = pcm[ch::2]
        n = len(x)
        energy = sum(v * v for v in x) or 1
        out.append({f: goertzel_power(x, f, rate) / (energy * n / 2.0) for f in freqs})
    return out
