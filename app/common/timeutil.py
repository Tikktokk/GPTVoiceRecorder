from __future__ import annotations

import datetime as _dt
import time


def utc_now() -> _dt.datetime:
    return _dt.datetime.now(_dt.timezone.utc)


def utc_iso(ts: float | None = None) -> str:
    if ts is None:
        dt = utc_now()
    else:
        dt = _dt.datetime.fromtimestamp(ts, _dt.timezone.utc)
    return dt.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def utc_date(ts: float | None = None) -> str:
    dt = utc_now() if ts is None else _dt.datetime.fromtimestamp(ts, _dt.timezone.utc)
    return dt.strftime("%Y-%m-%d")


def parse_iso(value: str) -> _dt.datetime:
    return _dt.datetime.fromisoformat(value.replace("Z", "+00:00"))


def monotonic() -> float:
    return time.monotonic()
