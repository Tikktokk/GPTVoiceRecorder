"""Continuous two-channel capture with one FFmpeg process.

Design (spec section 5):
  * Two PulseAudio inputs (user mic monitor, assistant sink monitor), mono each.
  * Common timebase: both inputs keep their wallclock timestamps (-copyts) and are
    shifted by the same -itsoffset -T0, so t=0 is the launch instant for both.
  * aresample async=1:min_hard_comp=0.05:first_pts=0 aligns each channel to that
    timeline: it pads the start, inserts silence for any capture gap >= 50 ms and
    never time-stretches (soft compensation would shift pitch). Every adjustment is
    measured by the framecrc tap and recorded as a gap event.
  * join -> stereo, left=user, right=assistant; FLAC s16 in 15 s Matroska segments.
  * Raw (pre-resample) packet timing of each input goes to its own framecrc file
    (one stream per muxer, so a stalled input never blocks the other's log).
"""

from __future__ import annotations

import csv
import os
import signal
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import List, Optional

from app.common.config import Settings
from app.recorder.timing import ChannelTimeline, FramecrcTail

CHUNK_DIR = "chunks"
SEGMENT_LIST = "chunks/segments.csv"
TAP_DIR = "timing"


def ffmpeg_version(binary: str = "ffmpeg") -> str:
    try:
        out = subprocess.run([binary, "-hide_banner", "-version"], capture_output=True,
                             text=True, timeout=10).stdout
        return out.splitlines()[0] if out else "unknown"
    except (OSError, subprocess.TimeoutExpired):
        return "unavailable"


def build_command(settings: Settings, mic_source: str, assistant_source: str, t0: float,
                  input_format: str = "pulse") -> List[str]:
    sr = settings.sample_rate
    frag_bytes = str(int(sr * 2 * 0.02))  # ~20 ms mono s16 fragments

    def pulse_input(device: str, name: str) -> List[str]:
        args = ["-thread_queue_size", "4096", "-probesize", "32", "-analyzeduration", "0",
                "-f", input_format]
        if input_format == "pulse":
            args += ["-name", name, "-stream_name", name, "-sample_rate", str(sr),
                     "-channels", "1", "-fragment_size", frag_bytes]
        return args + ["-itsoffset", f"-{t0:.6f}", "-i", device]

    graph = (
        "[0:a]asplit=2[m0][t0];[1:a]asplit=2[m1][t1];"
        f"[m0]aformat=sample_fmts=s16:sample_rates={sr}:channel_layouts=mono,"
        "aresample=async=1:min_hard_comp=0.05:first_pts=0[l];"
        f"[m1]aformat=sample_fmts=s16:sample_rates={sr}:channel_layouts=mono,"
        "aresample=async=1:min_hard_comp=0.05:first_pts=0[r];"
        "[l][r]join=inputs=2:channel_layout=stereo:map=0.0-FL|1.0-FR[out]"
    )
    return [
        settings.ffmpeg, "-nostdin", "-hide_banner", "-nostats", "-loglevel", "level+warning",
        *pulse_input(mic_source, "voicerec-recorder-mic"),
        *pulse_input(assistant_source, "voicerec-recorder-assistant"),
        "-copyts", "-filter_complex", graph,
        "-map", "[out]", "-c:a", "flac", "-sample_fmt", "s16", "-compression_level", "5",
        "-f", "segment", "-segment_time", str(settings.segment_seconds),
        "-segment_format", "matroska", "-reset_timestamps", "0",
        "-segment_format_options", "cluster_time_limit=2000", "-flush_packets", "1",
        "-segment_list", SEGMENT_LIST, "-segment_list_type", "csv",
        f"{CHUNK_DIR}/%06d.mka",
        "-map", "[t0]", "-c:a", "pcm_s16le", "-flush_packets", "1", "-f", "framecrc",
        f"{TAP_DIR}/mic.framecrc",
        "-map", "[t1]", "-c:a", "pcm_s16le", "-flush_packets", "1", "-f", "framecrc",
        f"{TAP_DIR}/assistant.framecrc",
    ]


def read_segment_list(session_dir: Path) -> List[dict]:
    """Closed segments as written by the segment muxer: filename,start,end."""
    path = Path(session_dir) / SEGMENT_LIST
    out: List[dict] = []
    try:
        with open(path, newline="") as fh:
            for row in csv.reader(fh):
                if len(row) >= 3:
                    try:
                        out.append({"file": f"{CHUNK_DIR}/{os.path.basename(row[0])}",
                                    "start_s": float(row[1]), "end_s": float(row[2])})
                    except ValueError:
                        continue
    except FileNotFoundError:
        pass
    return out


@dataclass
class RecorderHealth:
    running: bool
    exit_code: Optional[int]
    mic_stalled: bool
    assistant_stalled: bool
    closed_chunks: int
    seconds_since_chunk: Optional[float]
    elapsed_s: float
    problems: List[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.problems


class Recorder:
    def __init__(self, settings: Settings, session_dir: Path, mic_source: str,
                 assistant_source: str, input_format: str = "pulse"):
        self.settings = settings
        self.session_dir = Path(session_dir)
        self.mic_source = mic_source
        self.assistant_source = assistant_source
        self.input_format = input_format
        self.proc: Optional[subprocess.Popen] = None
        self.t0: Optional[float] = None
        self.t0_monotonic: Optional[float] = None
        self.stopped_monotonic: Optional[float] = None
        thr = settings.gap_threshold_ms / 1000.0
        self.mic = ChannelTimeline("user", settings.sample_rate, gap_threshold_s=thr)
        self.assistant = ChannelTimeline("assistant", settings.sample_rate, gap_threshold_s=thr)
        self._mic_tail = FramecrcTail(self.session_dir / TAP_DIR / "mic.framecrc", self.mic)
        self._asst_tail = FramecrcTail(self.session_dir / TAP_DIR / "assistant.framecrc", self.assistant)
        self._closed = 0
        self.stop_signal: Optional[str] = None
        self._last_chunk_monotonic: Optional[float] = None
        self.command: List[str] = []

    # -- lifecycle -----------------------------------------------------------------
    def start(self) -> None:
        if self.proc is not None:
            raise RuntimeError("recorder already started")
        (self.session_dir / CHUNK_DIR).mkdir(parents=True, exist_ok=True)
        (self.session_dir / TAP_DIR).mkdir(parents=True, exist_ok=True)
        self.t0 = time.time()
        self.t0_monotonic = time.monotonic()
        self.command = build_command(self.settings, self.mic_source, self.assistant_source,
                                     self.t0, self.input_format)
        log = open(self.session_dir / "ffmpeg.log", "ab")
        try:
            self.proc = subprocess.Popen(self.command, cwd=str(self.session_dir),
                                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                         stderr=log, start_new_session=True)
        finally:
            log.close()

    def wait_ready(self, timeout: float) -> List[str]:
        """Block until both inputs deliver audio past start-up; return problems (empty == ready)."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            self.poll_timing()
            if self.proc and self.proc.poll() is not None:
                return [f"recorder_exited: ffmpeg exited with {self.proc.returncode} during start"]
            if self.mic.settled and self.assistant.settled:
                return []
            time.sleep(0.1)
        problems = []
        if not self.mic.settled:
            problems.append("mic_no_audio: microphone source did not deliver steady audio")
        if not self.assistant.settled:
            problems.append("assistant_no_audio: assistant monitor did not deliver steady audio")
        return problems

    def poll_timing(self) -> None:
        now = time.monotonic()
        self._mic_tail.poll(now)
        self._asst_tail.poll(now)

    def health(self) -> RecorderHealth:
        now = time.monotonic()
        self.poll_timing()
        closed = len(read_segment_list(self.session_dir))
        if closed != self._closed:
            self._closed = closed
            self._last_chunk_monotonic = now
        exit_code = self.proc.poll() if self.proc else None
        running = self.proc is not None and exit_code is None
        elapsed = now - (self.t0_monotonic or now)
        since_chunk = now - (self._last_chunk_monotonic or self.t0_monotonic or now)
        h = RecorderHealth(
            running=running, exit_code=exit_code,
            mic_stalled=self.mic.stalled(now, self.settings.stall_seconds),
            assistant_stalled=self.assistant.stalled(now, self.settings.stall_seconds),
            closed_chunks=closed, seconds_since_chunk=since_chunk, elapsed_s=elapsed,
        )
        if not running:
            h.problems.append(f"recorder_exited: ffmpeg exit code {exit_code}")
        if h.mic_stalled:
            h.problems.append("mic_stalled: microphone source stopped delivering audio")
        if h.assistant_stalled:
            h.problems.append("assistant_stalled: assistant monitor stopped delivering audio")
        if elapsed > self.settings.segment_seconds + 15 and since_chunk > self.settings.segment_seconds + 15:
            h.problems.append("no_new_chunks: no segment closed recently")
        return h

    def stop(self, timeout: Optional[float] = None) -> Optional[int]:
        """Graceful stop: SIGINT lets FFmpeg close the open segment; escalate if needed."""
        if self.proc is None:
            return None
        timeout = self.settings.recorder_stop_timeout if timeout is None else timeout
        if self.proc.poll() is None:
            for sig, wait in ((signal.SIGINT, timeout), (signal.SIGTERM, 5.0), (signal.SIGKILL, 5.0)):
                try:
                    self.proc.send_signal(sig)
                    self.stop_signal = sig.name
                except ProcessLookupError:
                    break
                try:
                    self.proc.wait(timeout=wait)
                    break
                except subprocess.TimeoutExpired:
                    continue
        self.stopped_monotonic = time.monotonic()
        self.poll_timing()
        return self.proc.returncode

    @property
    def clean_exit(self) -> bool:
        """FFmpeg exits 255 after a requested SIGINT; that is a normal, finalised stop."""
        if self.proc is None or self.proc.returncode is None:
            return False
        return self.proc.returncode == 0 or (self.stop_signal == "SIGINT" and self.proc.returncode == 255)

    def kill(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait(timeout=5)

    @property
    def wallclock_elapsed_s(self) -> Optional[float]:
        if self.t0_monotonic is None:
            return None
        end = self.stopped_monotonic or time.monotonic()
        return end - self.t0_monotonic

    def timing_summary(self) -> dict:
        self.poll_timing()
        return {
            "t0_epoch": self.t0,
            "wallclock_elapsed_s": round(self.wallclock_elapsed_s or 0.0, 3),
            "user": self.mic.summary(),
            "assistant": self.assistant.summary(),
        }

    def gap_events(self) -> List[dict]:
        return [g.to_dict() for g in (self.mic.gaps + self.assistant.gaps)]
