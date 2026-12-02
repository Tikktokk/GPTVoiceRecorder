"""Entry point: python -m app.supervisor

Runs inside the browser container as the unprivileged desktop user (s6 service
svc-voicerec). Holds an exclusive lock so only one supervisor writes recordings.
"""

from __future__ import annotations

import asyncio
import fcntl
import logging
import os
import signal
import sys

from app.common.config import ConfigError, Settings
from app.common.ipc import serve_unix
from app.control.bridge import Bridge, read_token
from app.control.controllers import BridgeState, ExtensionController, ManualController, load_profile
from app.supervisor.recovery import recover
from app.supervisor.service import Supervisor
from app.supervisor.store import Store

log = logging.getLogger("voicerec")


def build_controller(settings: Settings):
    if settings.control_mode == "manual":
        return ManualController(), None
    profile_name = "chatgpt" if settings.target == "chatgpt" else settings.ui_profile
    state = BridgeState(load_profile(profile_name))
    return ExtensionController(state), state


async def main() -> int:
    logging.basicConfig(level=os.environ.get("VOICEREC_LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s", stream=sys.stderr)
    try:
        settings = Settings.from_env()
    except ConfigError as exc:
        log.error("configuration error: %s", exc)
        return 2

    settings.state_dir.mkdir(parents=True, exist_ok=True)
    settings.recordings_dir.mkdir(parents=True, exist_ok=True)
    lock_fh = open(settings.state_dir / "supervisor.lock", "w")
    try:
        fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        log.error("another supervisor holds the lock; refusing to start")
        return 3

    store = Store(settings.state_dir / "voicerec.sqlite3")
    controller, bridge_state = build_controller(settings)
    sup = Supervisor(settings, store, controller,
                     require_viewer_streams=os.environ.get("VOICEREC_REQUIRE_VIEWER_STREAMS", "true") == "true")

    # The bridge also serves the synthetic test page, so run it in every mode.
    token = read_token(settings.bridge_token_file)
    bridge = Bridge(settings.bridge_host, settings.bridge_port, bridge_state or BridgeState(
        load_profile(settings.ui_profile)), token)
    bridge.start()
    if settings.control_mode == "extension" and not token:
        log.error("extension mode needs a bridge token at %s", settings.bridge_token_file)
        return 2

    sup.recovering = True
    server = await serve_unix(settings.ipc_socket, {
        "status": lambda a: _wrap(sup.status, a),
        "start": sup.start,
        "stop": sup.stop,
        "heartbeat": sup.heartbeat,
        "viewer_event": sup.viewer_event,
        "ack": sup.ack,
        "delete": sup.delete,
        "events": sup.events,
        "devices": sup.devices,
    }, mode=settings.ipc_socket_mode)
    log.info("supervisor listening on %s (target=%s, control=%s, detector=%s, g0=%s)",
             settings.ipc_socket, settings.target, settings.control_mode, settings.detector,
             settings.g0_approved)
    try:
        results = await asyncio.to_thread(recover, settings, store)
        if results:
            log.info("recovered %d abandoned session(s)", len(results))
    finally:
        sup.recovering = False

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, stop.set)
    await stop.wait()
    log.info("shutting down")
    server.close()
    await sup.shutdown()
    bridge.stop()
    store.close()
    return 0


async def _wrap(fn, args):
    return fn(args)


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
