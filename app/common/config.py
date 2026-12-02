"""Environment-driven configuration (prefix VOICEREC_).

Every value has a safe default. Nothing here contains account credentials:
the ChatGPT login lives only in the Chromium profile volume.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import List, Optional

PREFIX = "VOICEREC_"


class ConfigError(ValueError):
    pass


def _env(name: str, default: str) -> str:
    return os.environ.get(PREFIX + name, default)


def _bool(name: str, default: bool) -> bool:
    raw = _env(name, "true" if default else "false").strip().lower()
    if raw in ("1", "true", "yes", "on"):
        return True
    if raw in ("0", "false", "no", "off", ""):
        return False
    raise ConfigError(f"{PREFIX}{name} must be true/false, got {raw!r}")


def _float(name: str, default: float) -> float:
    try:
        return float(_env(name, str(default)))
    except ValueError as exc:
        raise ConfigError(f"{PREFIX}{name} must be a number") from exc


def _int(name: str, default: int) -> int:
    try:
        return int(_env(name, str(default)))
    except ValueError as exc:
        raise ConfigError(f"{PREFIX}{name} must be an integer") from exc


def _list(name: str, default: str) -> List[str]:
    return [p.strip() for p in _env(name, default).split(",") if p.strip()]


CONTROL_MODES = ("manual", "extension")
DETECTORS = ("none", "tone", "openwakeword")
TARGETS = ("test", "chatgpt")


@dataclass
class Settings:
    # Paths
    recordings_dir: Path = Path("/srv/voice-recorder/recordings")
    state_dir: Path = Path("/srv/voice-recorder/state")
    ipc_socket: Path = Path("/run/voicerec-ipc/supervisor.sock")
    ipc_socket_mode: int = 0o660

    # Provider gate (spec section 2, G0). False => only synthetic/test targets.
    g0_approved: bool = False

    # Audio
    sample_rate: int = 48000
    segment_seconds: int = 15
    # Selkies plays the phone mic into null sink "input" and streams the monitor of
    # null sink "output" (the default sink Chromium plays into). We record both
    # monitors. Names are discovered from these candidate lists, never assumed.
    mic_sink: str = ""                # explicit; empty => first existing candidate
    assistant_sink: str = ""          # explicit; empty => default sink if it is a candidate
    mic_sink_candidates: List[str] = field(default_factory=lambda: ["input"])
    assistant_sink_candidates: List[str] = field(default_factory=lambda: ["output"])
    stable_mic_alias: str = "voicerec_mic"   # remap-source of the mic monitor, survives viewer reconnects
    manage_default_source: bool = True       # keep the default source inside the mic family
    browser_app_pattern: str = r"(?i)chrom"
    require_browser_on_mic: bool = True      # browser must be recording from the mic family before ready
    listening_copy: bool = True
    listening_bitrate: str = "64k"
    ffmpeg: str = "ffmpeg"
    ffprobe: str = "ffprobe"
    pactl: str = "pactl"

    # Lifecycle
    hard_timeout_seconds: int = 7200
    disconnect_grace_seconds: float = 15.0
    heartbeat_required: bool = True
    recorder_start_timeout: float = 10.0
    recorder_stop_timeout: float = 15.0
    voice_start_timeout: float = 20.0
    voice_stop_timeout: float = 5.0
    gap_threshold_ms: float = 50.0
    stall_seconds: float = 5.0
    manifest_flush_seconds: float = 5.0

    # Disk policy (decimal GB)
    disk_warn_gb: float = 20.0
    disk_reject_gb: float = 5.0
    disk_stop_gb: float = 2.0

    # Control
    control_mode: str = "manual"
    target: str = "test"
    bridge_host: str = "127.0.0.1"
    bridge_port: int = 47811
    bridge_token_file: Path = Path("/run/voicerec/bridge-token")
    ui_profile: str = "testvoice"

    # Stop-command detector (listens to the mic source only)
    detector: str = "tone"
    stop_model: str = "hey_jarvis"
    stop_threshold: float = 0.5
    stop_two_stage: bool = False
    stop_confirm_window: float = 4.0
    stop_refractory: float = 2.0
    tone_freqs: List[float] = field(default_factory=lambda: [1209.0, 1633.0])
    tone_min_seconds: float = 0.4

    def validate(self) -> "Settings":
        if self.control_mode not in CONTROL_MODES:
            raise ConfigError(f"control_mode must be one of {CONTROL_MODES}")
        if self.detector not in DETECTORS:
            raise ConfigError(f"detector must be one of {DETECTORS}")
        if self.target not in TARGETS:
            raise ConfigError(f"target must be one of {TARGETS}")
        if self.target == "chatgpt" and not self.g0_approved:
            raise ConfigError(
                "target=chatgpt requires VOICEREC_G0_APPROVED=true (spec gate G0: written "
                "provider permission for automated recording/UI control). Use target=test until then.")
        if self.control_mode == "extension" and self.target == "chatgpt" and not self.g0_approved:
            raise ConfigError("extension control against ChatGPT requires G0 approval")
        if self.sample_rate not in (16000, 24000, 44100, 48000):
            raise ConfigError("sample_rate must be 16000/24000/44100/48000")
        if not 2 <= self.segment_seconds <= 60:
            raise ConfigError("segment_seconds must be within 2..60")
        if not (self.disk_stop_gb < self.disk_reject_gb <= self.disk_warn_gb):
            raise ConfigError("disk thresholds must satisfy stop < reject <= warn")
        if self.hard_timeout_seconds < 60:
            raise ConfigError("hard_timeout_seconds must be >= 60")
        if self.mic_sink and self.mic_sink == self.assistant_sink:
            raise ConfigError("mic_sink and assistant_sink must differ (no cross-feed)")
        for name in (self.mic_sink, self.assistant_sink, self.stable_mic_alias):
            if name and not re.match(r"^[A-Za-z0-9_.\-:]+$", name):
                raise ConfigError(f"invalid PulseAudio device name {name!r}")
        return self

    @classmethod
    def from_env(cls) -> "Settings":
        s = cls(
            recordings_dir=Path(_env("RECORDINGS_DIR", str(cls.recordings_dir))),
            state_dir=Path(_env("STATE_DIR", str(cls.state_dir))),
            ipc_socket=Path(_env("IPC_SOCKET", str(cls.ipc_socket))),
            ipc_socket_mode=int(_env("IPC_SOCKET_MODE", "660"), 8),
            g0_approved=_bool("G0_APPROVED", False),
            sample_rate=_int("SAMPLE_RATE", 48000),
            segment_seconds=_int("SEGMENT_SECONDS", 15),
            mic_sink=_env("MIC_SINK", ""),
            assistant_sink=_env("ASSISTANT_SINK", ""),
            mic_sink_candidates=_list("MIC_SINK_CANDIDATES", "input"),
            assistant_sink_candidates=_list("ASSISTANT_SINK_CANDIDATES", "output"),
            stable_mic_alias=_env("STABLE_MIC_ALIAS", "voicerec_mic"),
            manage_default_source=_bool("MANAGE_DEFAULT_SOURCE", True),
            browser_app_pattern=_env("BROWSER_APP_PATTERN", r"(?i)chrom"),
            require_browser_on_mic=_bool("REQUIRE_BROWSER_ON_MIC", True),
            listening_copy=_bool("LISTENING_COPY", True),
            listening_bitrate=_env("LISTENING_BITRATE", "64k"),
            ffmpeg=_env("FFMPEG", "ffmpeg"),
            ffprobe=_env("FFPROBE", "ffprobe"),
            pactl=_env("PACTL", "pactl"),
            hard_timeout_seconds=_int("HARD_TIMEOUT_SECONDS", 7200),
            disconnect_grace_seconds=_float("DISCONNECT_GRACE_SECONDS", 15.0),
            heartbeat_required=_bool("HEARTBEAT_REQUIRED", True),
            recorder_start_timeout=_float("RECORDER_START_TIMEOUT", 10.0),
            recorder_stop_timeout=_float("RECORDER_STOP_TIMEOUT", 15.0),
            voice_start_timeout=_float("VOICE_START_TIMEOUT", 20.0),
            voice_stop_timeout=_float("VOICE_STOP_TIMEOUT", 5.0),
            gap_threshold_ms=_float("GAP_THRESHOLD_MS", 50.0),
            stall_seconds=_float("STALL_SECONDS", 5.0),
            manifest_flush_seconds=_float("MANIFEST_FLUSH_SECONDS", 5.0),
            disk_warn_gb=_float("DISK_WARN_GB", 20.0),
            disk_reject_gb=_float("DISK_REJECT_GB", 5.0),
            disk_stop_gb=_float("DISK_STOP_GB", 2.0),
            control_mode=_env("CONTROL_MODE", "manual"),
            target=_env("TARGET", "test"),
            bridge_host=_env("BRIDGE_HOST", "127.0.0.1"),
            bridge_port=_int("BRIDGE_PORT", 47811),
            bridge_token_file=Path(_env("BRIDGE_TOKEN_FILE", "/run/voicerec/bridge-token")),
            ui_profile=_env("UI_PROFILE", "testvoice"),
            detector=_env("DETECTOR", "tone"),
            stop_model=_env("STOP_MODEL", "hey_jarvis"),
            stop_threshold=_float("STOP_THRESHOLD", 0.5),
            stop_two_stage=_bool("STOP_TWO_STAGE", False),
            stop_confirm_window=_float("STOP_CONFIRM_WINDOW", 4.0),
            stop_refractory=_float("STOP_REFRACTORY", 2.0),
            tone_freqs=[float(x) for x in _list("TONE_FREQS", "1209,1633")],
            tone_min_seconds=_float("TONE_MIN_SECONDS", 0.4),
        )
        return s.validate()

    def public_summary(self) -> dict:
        """Non-secret settings safe to show on the status page / manifest."""
        out = {}
        for f in fields(self):
            v = getattr(self, f.name)
            out[f.name] = str(v) if isinstance(v, Path) else v
        return out


def bytes_per_hour(sample_rate: int, channels: int = 2, bytes_per_sample: int = 2) -> int:
    return sample_rate * channels * bytes_per_sample * 3600
