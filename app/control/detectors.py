"""Spoken stop-command detection on the microphone channel only.

The detector opens its own PulseAudio capture of the *mic* source (never the
assistant monitor), at 16 kHz mono, and feeds fixed 80 ms frames to a scorer.

Scorers:
  tone          dual-frequency test tone (synthetic tests, G1/G3 without speech)
  openwakeword  openWakeWord pre-trained model, e.g. "hey_jarvis" (optional dependency)

TwoStageTrigger turns raw detections into a stop decision: single stage, or a
distinct two-stage command (phrase, then the same/second phrase within a window)
when false stops occur. A refractory period prevents one utterance counting twice.
"""

from __future__ import annotations

import array
import logging
import math
import subprocess
import threading
import time
from typing import Callable, List, Optional

from app.common.config import Settings

log = logging.getLogger("voicerec.detector")

DETECT_RATE = 16000
FRAME_SAMPLES = 1280            # 80 ms, the openWakeWord frame size
FRAME_BYTES = FRAME_SAMPLES * 2


class TwoStageTrigger:
    def __init__(self, two_stage: bool, confirm_window: float, refractory: float,
                 min_separation: float = 0.8):
        self.two_stage = two_stage
        self.confirm_window = confirm_window
        self.refractory = refractory
        self.min_separation = min_separation
        self._last_hit: Optional[float] = None
        self._armed_at: Optional[float] = None
        self.fired = False

    def hit(self, t: float) -> str:
        """Register a detection at time t. Returns 'ignored' | 'armed' | 'fire'."""
        if self.fired:
            return "ignored"
        if self._last_hit is not None and t - self._last_hit < (
                self.min_separation if self._armed_at is not None else self.refractory):
            return "ignored"
        self._last_hit = t
        if not self.two_stage:
            self.fired = True
            return "fire"
        if self._armed_at is not None and t - self._armed_at <= self.confirm_window:
            self.fired = True
            return "fire"
        self._armed_at = t
        return "armed"

    def expire(self, t: float) -> bool:
        if self._armed_at is not None and t - self._armed_at > self.confirm_window:
            self._armed_at = None
            return True
        return False


class Scorer:
    name = "base"

    def score(self, frame: bytes) -> bool:  # True == detection in this frame
        raise NotImplementedError


def goertzel_power(samples: array.array, freq: float, rate: int) -> float:
    k = 2.0 * math.cos(2.0 * math.pi * freq / rate)
    s1 = s2 = 0.0
    for x in samples:
        s0 = x + k * s1 - s2
        s2, s1 = s1, s0
    return s1 * s1 + s2 * s2 - k * s1 * s2


class ToneScorer(Scorer):
    """Detects a sustained dual tone (both frequencies dominant) for min_seconds."""

    name = "tone"

    def __init__(self, freqs: List[float], min_seconds: float, rate: int = DETECT_RATE,
                 min_level: float = 300.0):
        self.freqs = freqs
        self.need = max(1, int(round(min_seconds / (FRAME_SAMPLES / rate))))
        self.rate = rate
        self.min_level = min_level
        self.run = 0

    def score(self, frame: bytes) -> bool:
        samples = array.array("h")
        samples.frombytes(frame)
        n = len(samples)
        if n == 0:
            return False
        energy = sum(x * x for x in samples)
        if energy / n < self.min_level ** 2:
            self.run = 0
            return False
        # Goertzel power of a pure tone with amplitude A over N samples is ~ (A*N/2)^2;
        # total energy is ~ N*A^2/2, so a tone's share is power / (energy * N / 2).
        shares = [goertzel_power(samples, f, self.rate) / (energy * n / 2.0) for f in self.freqs]
        present = all(s > 0.2 for s in shares)
        self.run = self.run + 1 if present else 0
        if self.run >= self.need:
            self.run = 0
            return True
        return False


class OpenWakeWordScorer(Scorer):
    name = "openwakeword"

    def __init__(self, model: str, threshold: float):
        try:
            import numpy as np  # noqa: F401
            from openwakeword.model import Model
        except ImportError as exc:  # pragma: no cover - depends on optional install
            raise RuntimeError("openwakeword is not installed in this image "
                               "(build with WAKEWORD=1, see deploy/browser/Dockerfile)") from exc
        import numpy as np
        try:
            # ONNX Runtime's Linux builds embed Microsoft 1DS telemetry; the image also sets
            # ORT_DISABLE_TELEMETRY=1. Nothing from this service may leave the host.
            import onnxruntime
            onnxruntime.disable_telemetry_events()
        except (ImportError, AttributeError):  # pragma: no cover - depends on optional install
            pass
        self._np = np
        self.model_name = model
        self.threshold = threshold
        self.model = Model(wakeword_models=[model], inference_framework="onnx")

    def score(self, frame: bytes) -> bool:  # pragma: no cover - needs model files
        audio = self._np.frombuffer(frame, dtype=self._np.int16)
        scores = self.model.predict(audio)
        return any(v >= self.threshold for v in scores.values())


def make_scorer(settings: Settings) -> Optional[Scorer]:
    if settings.detector == "none":
        return None
    if settings.detector == "tone":
        return ToneScorer(settings.tone_freqs, settings.tone_min_seconds)
    return OpenWakeWordScorer(settings.stop_model, settings.stop_threshold)


class StopDetector:
    """Captures the mic source and calls on_event('armed'|'stop') from a worker thread."""

    def __init__(self, settings: Settings, scorer: Scorer, on_event: Callable[[str, float], None],
                 input_format: str = "pulse"):
        self.settings = settings
        self.scorer = scorer
        self.on_event = on_event
        self.input_format = input_format
        self.trigger = TwoStageTrigger(settings.stop_two_stage, settings.stop_confirm_window,
                                       settings.stop_refractory)
        self.proc: Optional[subprocess.Popen] = None
        self.thread: Optional[threading.Thread] = None
        self._stop = threading.Event()
        self.error: Optional[str] = None
        self.frames = 0

    def command(self, source: str) -> List[str]:
        args = [self.settings.ffmpeg, "-nostdin", "-hide_banner", "-nostats", "-loglevel", "error",
                "-probesize", "32", "-analyzeduration", "0", "-f", self.input_format]
        if self.input_format == "pulse":
            args += ["-name", "voicerec-detector", "-stream_name", "voicerec-detector",
                     "-sample_rate", str(DETECT_RATE), "-channels", "1", "-fragment_size", "1280"]
        return args + ["-i", source, "-ac", "1", "-ar", str(DETECT_RATE), "-f", "s16le", "pipe:1"]

    def start(self, mic_source: str) -> None:
        self.proc = subprocess.Popen(self.command(mic_source), stdin=subprocess.DEVNULL,
                                     stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                     start_new_session=True)
        self.thread = threading.Thread(target=self._loop, name="stop-detector", daemon=True)
        self.thread.start()

    def _loop(self) -> None:
        assert self.proc and self.proc.stdout
        buf = b""
        while not self._stop.is_set():
            chunk = self.proc.stdout.read(FRAME_BYTES - len(buf))
            if not chunk:
                if not self._stop.is_set():
                    self.error = "detector capture ended"
                break
            buf += chunk
            if len(buf) < FRAME_BYTES:
                continue
            frame, buf = buf, b""
            self.frames += 1
            now = time.monotonic()
            self.trigger.expire(now)
            try:
                hit = self.scorer.score(frame)
            except Exception as exc:  # noqa: BLE001
                self.error = f"scorer failed: {type(exc).__name__}"
                break
            if hit:
                outcome = self.trigger.hit(now)
                if outcome == "armed":
                    self.on_event("armed", now)
                elif outcome == "fire":
                    self.on_event("stop", now)

    @property
    def alive(self) -> bool:
        return self.proc is not None and self.proc.poll() is None and self.error is None

    def stop(self) -> None:
        self._stop.set()
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        if self.thread:
            self.thread.join(timeout=3)
