"""Tiny IPC client for Selkies hooks and operators.

  python -m app.supervisor.notify viewer connected|disconnected   (SELKIES_RUN_AFTER_*)
  python -m app.supervisor.notify status
  python -m app.supervisor.notify stop          (emergency stop from a shell)
"""

from __future__ import annotations

import json
import sys

from app.common.config import Settings
from app.common.ipc import IPCError, call_sync


def main(argv) -> int:
    settings = Settings.from_env()
    try:
        if argv[:1] == ["viewer"] and len(argv) == 2:
            out = call_sync(settings.ipc_socket, "viewer_event", {"event": argv[1]}, timeout=5)
        elif argv == ["status"]:
            out = call_sync(settings.ipc_socket, "status")
        elif argv == ["stop"]:
            out = call_sync(settings.ipc_socket, "stop", {"reason": "manual_stop", "wait": True}, timeout=900)
        elif argv == ["devices"]:
            out = call_sync(settings.ipc_socket, "devices")
        else:
            print(__doc__, file=sys.stderr)
            return 2
    except IPCError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(out, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
