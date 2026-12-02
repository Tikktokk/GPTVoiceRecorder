"""Session manifest: the durable, human-readable record of one recording.

The manifest never contains credentials or transcript text. It is written
atomically (temp + fsync + rename + dir fsync) on every material change.
"""

from __future__ import annotations

import platform
import threading
from pathlib import Path
from typing import Any, Dict, Optional

from app import __version__
from app.common.fsutil import atomic_write_json, read_json
from app.common.timeutil import utc_iso

SCHEMA_VERSION = 1
MANIFEST_NAME = "manifest.json"

# Manifest status values (terminal ones are final for the archive).
ACTIVE_STATUSES = ("connecting", "arming", "active", "stopping", "finalising")
TERMINAL_STATUSES = ("complete", "partial", "error", "interrupted")


class Manifest:
    def __init__(self, path: Path, data: Dict[str, Any]):
        self.path = Path(path)
        self.data = data
        self._lock = threading.Lock()

    @classmethod
    def create(cls, session_dir: Path, session_id: str, *, settings_summary: Dict[str, Any],
               target: str, control_mode: str, g0_approved: bool) -> "Manifest":
        data: Dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "session_id": session_id,
            "status": "connecting",
            "state_history": [],
            "started_utc": utc_iso(),
            "ended_utc": None,
            "last_alive_utc": utc_iso(),
            "stop_reason": None,
            "target": target,
            "control_mode": control_mode,
            "g0_approved": g0_approved,
            "voice": {"verified": False, "evidence": [], "state": "not_started"},
            "audio": {
                "sample_rate": settings_summary.get("sample_rate", 48000),
                "sample_format": "s16",
                "channels": 2,
                "channel_map": {"left": "user_microphone", "right": "assistant_output"},
                "master_codec": "flac",
                "chunk_container": "matroska",
                "segment_seconds": settings_summary.get("segment_seconds", 15),
            },
            "sources": {},
            "recorder": {},
            "chunks": [],
            "gaps": [],
            "timing": {},
            "system_audio_events": [],
            "final": None,
            "listening": None,
            "loss": None,
            "warnings": [],
            "errors": [],
            "versions": {"app": __version__, "python": platform.python_version()},
        }
        m = cls(Path(session_dir) / MANIFEST_NAME, data)
        m.save()
        return m

    @classmethod
    def load(cls, session_dir: Path) -> "Manifest":
        path = Path(session_dir) / MANIFEST_NAME
        return cls(path, read_json(path))

    @property
    def session_dir(self) -> Path:
        return self.path.parent

    def set_status(self, status: str, note: Optional[str] = None) -> None:
        with self._lock:
            self.data["status"] = status
            entry = {"state": status, "at": utc_iso()}
            if note:
                entry["note"] = note
            self.data["state_history"].append(entry)
        self.save()

    def update(self, **fields: Any) -> None:
        with self._lock:
            self.data.update(fields)
        self.save()

    def append(self, key: str, item: Any, save: bool = True) -> None:
        with self._lock:
            self.data.setdefault(key, []).append(item)
        if save:
            self.save()

    def touch(self) -> None:
        with self._lock:
            self.data["last_alive_utc"] = utc_iso()
        self.save()

    def save(self) -> None:
        with self._lock:
            snapshot = dict(self.data)
        atomic_write_json(self.path, snapshot)
