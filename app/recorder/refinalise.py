"""Re-run finalisation for one stored session and update its manifest.

  python -m app.recorder.refinalise <date>/<session-id>

Use after freeing disk space (``insufficient_space_for_finalisation``) or after restoring
chunks. Check that no session is active first (``make status``). Never upgrades a
non-complete session to "complete": the original stop was already judged.
"""

from __future__ import annotations

import sys
from pathlib import Path

from app.common.config import Settings
from app.common.fsutil import resolve_under
from app.common.timeutil import utc_iso
from app.recorder.finalise import finalise
from app.recorder.manifest import ACTIVE_STATUSES, Manifest


def refinalise(settings: Settings, session_dir: Path) -> dict:
    m = Manifest.load(session_dir)
    previous = m.data.get("status")
    if previous in ACTIVE_STATUSES:
        raise RuntimeError(f"session is {previous}; stop it (or let recovery run) first")
    loss = m.data.get("loss") or {}
    wall = loss.get("wallclock_elapsed_s") or (m.data.get("timing") or {}).get("wallclock_elapsed_s")
    was_complete = previous == "complete"
    res = finalise(settings, session_dir, wallclock_elapsed_s=wall, recorder_clean_exit=was_complete)
    if was_complete and res.integrity == "complete":
        status = "complete"
    elif res.final or any(c.get("valid") for c in res.chunks):
        status = "partial"
    else:
        status = "error"
    recorder_gaps = [g for g in m.data.get("gaps") or [] if g.get("kind") != "missing_chunk"]
    history = m.data.get("refinalised") or []
    history.append({"at": utc_iso(), "previous_status": previous,
                    "previous_errors": m.data.get("errors") or []})
    m.update(chunks=res.chunks, final=res.final, listening=res.listening,
             gaps=recorder_gaps + res.gaps, loss=res.loss, errors=res.problems,
             warnings=(m.data.get("warnings") or []) + res.warnings, refinalised=history)
    m.set_status(status, note="re-finalised")
    return {"status": status, "integrity": res.integrity, "problems": res.problems,
            "duration_s": (res.final or {}).get("duration_s")}


def main(argv) -> int:
    if len(argv) != 1 or argv[0].count("/") != 1:
        print(__doc__, file=sys.stderr)
        return 2
    settings = Settings.from_env()
    date, sid = argv[0].split("/")
    sdir = resolve_under(settings.recordings_dir, date, sid)
    result = refinalise(settings, sdir)
    try:  # keep the archive index in step (the manifest stays the source of truth)
        from app.supervisor.store import Store
        m = Manifest.load(sdir)
        Store(settings.state_dir / "voicerec.sqlite3").upsert_session(
            sid, f"{date}/{sid}", m.data["started_utc"], result["status"],
            duration_s=result["duration_s"], bytes=(m.data.get("final") or {}).get("bytes"))
    except Exception as exc:  # noqa: BLE001 - index is rebuildable
        print(f"note: session index not updated: {exc}", file=sys.stderr)
    print(result)
    return 0 if result["status"] != "error" else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
