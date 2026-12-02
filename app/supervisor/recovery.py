"""Startup recovery (spec 4): stop orphaned capture processes, then finalise every
abandoned session directory as interrupted/partial. Never restarts Voice."""

from __future__ import annotations

import logging
import os
import signal
import time
from pathlib import Path
from typing import List, Optional

from app.common.config import Settings
from app.common.fsutil import UUID_RE, DATE_RE
from app.common.timeutil import parse_iso, utc_iso
from app.recorder.finalise import finalise
from app.recorder.manifest import ACTIVE_STATUSES, Manifest
from app.supervisor.store import Store

log = logging.getLogger("voicerec.recovery")
ORPHAN_MARKERS = (b"voicerec-recorder-", b"voicerec-detector")


def find_orphans(proc_root: Path = Path("/proc")) -> List[int]:
    me = os.getpid()
    pids = []
    try:
        entries = os.listdir(proc_root)
    except FileNotFoundError:
        return pids
    for entry in entries:
        if not entry.isdigit() or int(entry) == me:
            continue
        try:
            cmdline = (proc_root / entry / "cmdline").read_bytes()
        except (FileNotFoundError, PermissionError, ProcessLookupError):
            continue
        if any(m in cmdline for m in ORPHAN_MARKERS):
            pids.append(int(entry))
    return pids


def stop_orphans(timeout: float = 15.0) -> List[int]:
    pids = find_orphans()
    for pid in pids:
        try:
            os.kill(pid, signal.SIGINT)  # let FFmpeg close its open segment
        except ProcessLookupError:
            pass
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and any(_alive(p) for p in pids):
        time.sleep(0.2)
    for pid in pids:
        if _alive(pid):
            try:
                os.kill(pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
    return pids


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def abandoned_sessions(recordings_dir: Path) -> List[Path]:
    out = []
    root = Path(recordings_dir)
    if not root.exists():
        return out
    for date_dir in sorted(root.iterdir()):
        if not date_dir.is_dir() or not DATE_RE.match(date_dir.name):
            continue
        for sdir in sorted(date_dir.iterdir()):
            if not sdir.is_dir() or not UUID_RE.match(sdir.name):
                continue
            try:
                m = Manifest.load(sdir)
            except (FileNotFoundError, ValueError):
                continue
            if m.data.get("status") in ACTIVE_STATUSES:
                out.append(sdir)
    return out


def recover(settings: Settings, store: Store) -> List[dict]:
    results = []
    orphans = stop_orphans()
    if orphans:
        store.event("orphans_stopped", pids=orphans)
    for sdir in abandoned_sessions(settings.recordings_dir):
        m = Manifest.load(sdir)
        sid = m.data["session_id"]
        prev = m.data.get("status")
        m.set_status("interrupted", note=f"supervisor restarted while {prev}")
        wall: Optional[float] = None
        try:
            wall = (parse_iso(m.data["last_alive_utc"]) - parse_iso(m.data["started_utc"])).total_seconds()
        except (KeyError, ValueError):
            pass
        res = finalise(settings, sdir, wallclock_elapsed_s=None, recorder_clean_exit=False)
        status = "partial" if res.final or any(c.get("valid") for c in res.chunks) else "error"
        m.update(chunks=res.chunks, final=res.final, listening=res.listening,
                 gaps=m.data.get("gaps", []) + res.gaps,
                 loss={**res.loss, "last_alive_elapsed_s": wall,
                       "note": "recovered after restart; audio after the last closed segment may be lost"},
                 errors=m.data.get("errors", []) + res.problems,
                 warnings=m.data.get("warnings", []) + res.warnings,
                 stop_reason=m.data.get("stop_reason") or "supervisor_restart",
                 ended_utc=m.data.get("ended_utc") or m.data.get("last_alive_utc") or utc_iso())
        m.set_status(status, note="recovered")
        rel = f"{sdir.parent.name}/{sdir.name}"
        store.upsert_session(sid, rel, m.data["started_utc"], status,
                             ended_utc=m.data["ended_utc"], stop_reason=m.data["stop_reason"],
                             duration_s=(res.final or {}).get("duration_s"),
                             bytes=(res.final or {}).get("bytes"))
        store.event("session_recovered", sid, previous=prev, status=status)
        results.append({"session_id": sid, "status": status})
    return results
