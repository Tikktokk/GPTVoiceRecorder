"""Read-only view of the recordings directory (the gateway mounts it read-only).

The filesystem is the source of truth: each session directory has a manifest.
Only names matching <YYYY-MM-DD>/<uuid4> are ever listed or resolved.
"""

from __future__ import annotations

import json
import os
import re
import shutil
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from app.common.fsutil import DATE_RE, UUID_RE, is_session_id, resolve_under

DOWNLOADABLE = {
    "conversation.flac": "audio/flac",
    "listening.opus": "audio/ogg",
    "manifest.json": "application/json",
}
CHUNK_FILE = re.compile(r"^chunks/\d{6}(\.salvaged)?\.mka$")


class Catalog:
    def __init__(self, root: Path):
        self.root = Path(root)
        self._cache: Dict[str, Tuple[float, Dict[str, Any]]] = {}

    def _session_dirs(self) -> List[Path]:
        out = []
        if not self.root.exists():
            return out
        for d in self.root.iterdir():
            if d.is_dir() and DATE_RE.match(d.name):
                for s in d.iterdir():
                    if s.is_dir() and UUID_RE.match(s.name):
                        out.append(s)
        return out

    def _manifest(self, sdir: Path) -> Optional[Dict[str, Any]]:
        path = sdir / "manifest.json"
        try:
            mtime = path.stat().st_mtime
        except FileNotFoundError:
            return None
        key = str(sdir)
        hit = self._cache.get(key)
        if hit and hit[0] == mtime:
            return hit[1]
        try:
            data = json.loads(path.read_text())
        except (OSError, ValueError):
            return None
        self._cache[key] = (mtime, data)
        return data

    @staticmethod
    def summary(sdir: Path, m: Dict[str, Any]) -> Dict[str, Any]:
        final = m.get("final") or {}
        files = [f for f in DOWNLOADABLE if (sdir / f).exists()]
        return {
            "id": m.get("session_id"), "date": sdir.parent.name,
            "started_utc": m.get("started_utc"), "ended_utc": m.get("ended_utc"),
            "status": m.get("status"), "stop_reason": m.get("stop_reason"),
            "duration_s": final.get("duration_s") or (m.get("loss") or {}).get("recorded_s"),
            "bytes": final.get("bytes"), "files": files, "target": m.get("target"),
            "problems": (m.get("errors") or [])[-3:],
        }

    def list(self) -> List[Dict[str, Any]]:
        items = []
        for sdir in self._session_dirs():
            m = self._manifest(sdir)
            if m and m.get("session_id") == sdir.name:
                items.append(self.summary(sdir, m))
        items.sort(key=lambda x: x.get("started_utc") or "", reverse=True)
        return items

    def find(self, session_id: str) -> Optional[Path]:
        if not is_session_id(session_id) or not self.root.exists():
            return None
        for d in self.root.iterdir():
            if d.is_dir() and DATE_RE.match(d.name) and (d / session_id).is_dir():
                return resolve_under(self.root, d.name, session_id)
        return None

    def detail(self, session_id: str) -> Optional[Dict[str, Any]]:
        sdir = self.find(session_id)
        if not sdir:
            return None
        m = self._manifest(sdir)
        if not m:
            return None
        chunks = [c.get("file") for c in m.get("chunks") or [] if c.get("file")
                  and CHUNK_FILE.match(c["file"]) and (sdir / c["file"]).exists()]
        return {"summary": self.summary(sdir, m), "manifest": m, "chunk_files": chunks}

    def file(self, session_id: str, name: str) -> Optional[Tuple[Path, str]]:
        sdir = self.find(session_id)
        if not sdir:
            return None
        if name in DOWNLOADABLE:
            ctype = DOWNLOADABLE[name]
        elif CHUNK_FILE.match(name):
            ctype = "audio/x-matroska"
        else:
            return None
        try:
            path = resolve_under(sdir, *name.split("/"))
        except ValueError:
            return None
        if not path.is_file() or path.is_symlink():
            return None
        return path, ctype

    def storage(self) -> Dict[str, Any]:
        used = 0
        for sdir in self._session_dirs():
            for dirpath, _d, files in os.walk(sdir):
                for f in files:
                    try:
                        used += os.lstat(os.path.join(dirpath, f)).st_size
                    except FileNotFoundError:
                        pass
        try:
            du = shutil.disk_usage(self.root)
            free, total = du.free, du.total
        except FileNotFoundError:
            free = total = 0
        hours_left = free / 691_200_000 if free else 0
        return {"used_bytes": used, "free_bytes": free, "total_bytes": total,
                "pcm_hours_left": round(hours_left, 1)}
