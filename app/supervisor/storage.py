"""Disk policy (spec 5.1): warn < 20 GB, reject new sessions < 5 GB or when the
projected session plus finalisation would not fit, stop safely < 2 GB.
Retention is owner-selected; nothing is deleted automatically."""

from __future__ import annotations

import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from app.common.config import Settings, bytes_per_hour

GB = 1_000_000_000


@dataclass
class DiskState:
    free_bytes: int
    total_bytes: int
    level: str            # "ok" | "warn" | "reject" | "stop"
    projected_session_bytes: int
    message: Optional[str] = None

    def to_dict(self) -> dict:
        return {"free_gb": round(self.free_bytes / GB, 2), "total_gb": round(self.total_bytes / GB, 2),
                "level": self.level, "projected_session_gb": round(self.projected_session_bytes / GB, 2),
                "message": self.message}


def projected_bytes(settings: Settings) -> int:
    """Worst case: PCM-sized chunks for the hard timeout, plus an equal master during finalisation."""
    hours = settings.hard_timeout_seconds / 3600.0
    per_hour = bytes_per_hour(settings.sample_rate)
    return int(per_hour * hours * 2)


def disk_state(settings: Settings, path: Optional[Path] = None) -> DiskState:
    usage = shutil.disk_usage(path or settings.recordings_dir)
    proj = projected_bytes(settings)
    free = usage.free
    if free < settings.disk_stop_gb * GB:
        level, msg = "stop", f"Free space below {settings.disk_stop_gb} GB: recording stops"
    elif free < settings.disk_reject_gb * GB:
        level, msg = "reject", f"Free space below {settings.disk_reject_gb} GB: new sessions refused"
    elif free - settings.disk_stop_gb * GB < proj:
        level, msg = "reject", "Not enough free space for a full-length session plus finalisation"
    elif free < settings.disk_warn_gb * GB:
        level, msg = "warn", f"Free space below {settings.disk_warn_gb} GB"
    else:
        level, msg = "ok", None
    return DiskState(free, usage.total, level, proj, msg)
