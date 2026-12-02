"""Per-channel capture timeline audit from FFmpeg's framecrc tap.

FFmpeg writes one framecrc file per raw input (before any resampling). Each
packet line is ``stream, dts, pts, duration, size, checksum`` in the time base
declared by the ``#tb`` header. Timestamps are wallclock-based (pulse demuxer)
and shifted by ``-itsoffset -T0`` so both channels share the launch instant as
origin.

From those lines we derive, per channel:
  * received samples vs. timeline span  -> silence that aresample must insert
  * sudden timeline jumps               -> explicit gap events
  * no new packets for N seconds        -> stall (source or recorder failure)
"""

from __future__ import annotations

import os
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path
from typing import Deque, List, Optional, Tuple


@dataclass
class GapEvent:
    channel: str
    at_s: float          # position on the session timeline (seconds from launch)
    duration_s: float    # positive: missing media filled with silence; negative: overlap trimmed
    kind: str            # "gap" | "overlap"

    def to_dict(self) -> dict:
        return {"channel": self.channel, "at_s": round(self.at_s, 3),
                "duration_s": round(self.duration_s, 3), "kind": self.kind}


@dataclass
class ChannelTimeline:
    channel: str
    sample_rate: int
    gap_threshold_s: float = 0.05
    window_s: float = 2.0
    settle_s: float = 1.5   # enough audio to call the channel ready
    # PulseAudio's wallclock timestamps keep converging for ~1-2 s (longer under load); jumps
    # inside this window are startup alignment, reported as such, not as gap events.
    startup_window_s: float = 3.0

    tb: Fraction = Fraction(1, 48000)
    first_pts_s: Optional[float] = None
    end_pts_s: Optional[float] = None
    samples: int = 0
    packets: int = 0
    last_packet_monotonic: Optional[float] = None
    gaps: List[GapEvent] = field(default_factory=list)
    startup_adjust_s: Optional[float] = None   # excess absorbed while timestamps settled
    _baseline_excess: float = 0.0
    _history: Deque[Tuple[float, float]] = field(default_factory=deque)

    @property
    def received_s(self) -> float:
        return self.samples / float(self.sample_rate)

    @property
    def span_s(self) -> float:
        if self.first_pts_s is None or self.end_pts_s is None:
            return 0.0
        return self.end_pts_s - self.first_pts_s

    @property
    def excess_s(self) -> float:
        """Timeline span minus received audio: >0 means silence will be inserted."""
        return self.span_s - self.received_s

    @property
    def start_offset_s(self) -> float:
        return self.first_pts_s or 0.0

    @property
    def settled(self) -> bool:
        return self.startup_adjust_s is not None

    @property
    def post_settle_excess_s(self) -> float:
        return self.excess_s - (self.startup_adjust_s or 0.0)

    def feed_header(self, line: str) -> None:
        # "#tb 0: 1/48000"
        if line.startswith("#tb"):
            try:
                num, den = line.split(":", 1)[1].strip().split("/")
                self.tb = Fraction(int(num), int(den))
            except (ValueError, IndexError):
                pass

    def feed_packet(self, pts: int, duration: int, now_monotonic: float) -> None:
        pts_s = float(pts * self.tb)
        dur_s = float(duration * self.tb)
        nsamp = int(round(dur_s * self.sample_rate))
        if self.first_pts_s is None:
            self.first_pts_s = pts_s
        self.samples += nsamp
        self.packets += 1
        self.end_pts_s = max(self.end_pts_s or 0.0, pts_s + dur_s)
        self.last_packet_monotonic = now_monotonic

        excess = self.excess_s
        elapsed = pts_s + dur_s - self.first_pts_s
        if self.startup_adjust_s is None and elapsed < self.settle_s:
            return
        if elapsed < max(self.startup_window_s, self.settle_s):
            self.startup_adjust_s = excess
            self._baseline_excess = excess
            return
        self._history.append((pts_s, excess))
        while self._history and pts_s - self._history[0][0] > self.window_s:
            self._history.popleft()
        delta = excess - self._baseline_excess
        if abs(delta) >= self.gap_threshold_s:
            # Attribute the change to the start of the window where it accumulated.
            start_at = pts_s
            for t, ex in self._history:
                if abs(ex - self._baseline_excess) >= self.gap_threshold_s / 2:
                    start_at = t
                    break
            self.gaps.append(GapEvent(self.channel, start_at, delta, "gap" if delta > 0 else "overlap"))
            self._baseline_excess = excess
            self._history.clear()   # the next event starts from here, not from this window

    def stalled(self, now_monotonic: float, stall_s: float) -> bool:
        if self.last_packet_monotonic is None:
            return False
        return now_monotonic - self.last_packet_monotonic > stall_s

    def summary(self) -> dict:
        return {
            "packets": self.packets,
            "received_s": round(self.received_s, 3),
            "timeline_span_s": round(self.span_s, 3),
            "start_offset_s": round(self.start_offset_s, 3),
            "startup_alignment_s": round(self.startup_adjust_s or 0.0, 3),
            "inserted_silence_estimate_s": round(max(self.post_settle_excess_s, 0.0), 3),
            "trimmed_estimate_s": round(max(-self.post_settle_excess_s, 0.0), 3),
            "gap_events": len(self.gaps),
        }


class FramecrcTail:
    """Incrementally parse a growing framecrc file into a ChannelTimeline."""

    def __init__(self, path: Path, timeline: ChannelTimeline):
        self.path = Path(path)
        self.timeline = timeline
        self._offset = 0
        self._partial = b""
        # The supervisor polls from the event loop and from worker threads; without this
        # lock two polls can read the same bytes and feed packets twice.
        self._lock = threading.Lock()

    def poll(self, now_monotonic: Optional[float] = None) -> int:
        with self._lock:
            return self._poll(now_monotonic)

    def _poll(self, now_monotonic: Optional[float]) -> int:
        now = time.monotonic() if now_monotonic is None else now_monotonic
        try:
            size = os.path.getsize(self.path)
        except FileNotFoundError:
            return 0
        if size <= self._offset:
            return 0
        with open(self.path, "rb") as fh:
            fh.seek(self._offset)
            data = fh.read(size - self._offset)
        self._offset = size
        data = self._partial + data
        lines = data.split(b"\n")
        self._partial = lines.pop()  # incomplete tail
        n = 0
        for raw in lines:
            line = raw.decode("ascii", "replace").strip()
            if not line:
                continue
            if line.startswith("#"):
                self.timeline.feed_header(line)
                continue
            parts = [p.strip() for p in line.split(",")]
            if len(parts) < 5:
                continue
            try:
                pts = int(parts[2])
                duration = int(parts[3])
            except ValueError:
                continue
            self.timeline.feed_packet(pts, duration, now)
            n += 1
        return n
