"""Full-stack session inside the real browser container (no phone needed).

Run inside the running browser service as the desktop user:
  docker compose ... exec -T browser s6-setuidgid abc sh -c \
      'cd /opt/voicerec && python3 /opt/voicerec/tests/stack/stack_session.py'
(the dev compose override bind-mounts tests/ for this; see deploy/dev/README.md)

Stands in for the phone only: a "pcmflux" playback stream into the mic sink (phone voice,
330 Hz) and a "pcmflux" capture of the assistant monitor (phone speaker). Everything else is
real: the supervisor, the extension clicking the synthetic Voice page in Chromium, Chromium's
microphone capture and playback, the recorder, the stop-command detector and finalisation.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time

sys.path.insert(0, "/opt/voicerec")
from app.common.ipc import call_sync  # noqa: E402

SOCK = os.environ.get("VOICEREC_IPC_SOCKET", "/run/voicerec-ipc/supervisor.sock")
CLIENT = "stacktest0001"
OWNER = "stack-test-owner"


def ipc(op, **args):
    return call_sync(SOCK, op, args, timeout=30)


def stream(cmd_audio: str, pacat: list) -> subprocess.Popen:
    return subprocess.Popen(f"{cmd_audio} | {' '.join(pacat)}", shell=True,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)


def play(src_args: str, app: str, sink: str = "input") -> subprocess.Popen:
    src = f"ffmpeg -nostdin -loglevel error -re {src_args} -af apad=pad_dur=1 -ar 48000 -ac 2 -f s16le -"
    return stream(src, ["pacat", "--playback", "-d", sink, "--raw", "--format=s16le", "--rate=48000",
                        "--channels=2", f"--client-name={app}", f"--property=application.name={app}",
                        "--latency-msec=40"])


def tone(expr: str, seconds: float, app: str, sink: str = "input") -> subprocess.Popen:
    return play(f"-f lavfi -i '{expr}:sample_rate=48000:duration={seconds}'", app, sink)


def main() -> int:
    # "Phone voice": 330 Hz until 18 s, then silence on a live stream (the owner stops talking
    # before saying the stop phrase; a constant pure tone under the phrase is unrealistic and
    # measurably lowers openWakeWord's score).
    phone_mic = tone("aevalsrc=exprs=0.125*sin(2*PI*330*t)*lt(t\\,18)", 600, "pcmflux")
    phone_spk = subprocess.Popen(["pacat", "--record", "-d", "output.monitor", "--raw", "--client-name=pcmflux",
                                  "--property=application.name=pcmflux"],
                                 stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, start_new_session=True)
    try:
        time.sleep(1.5)
        ipc("viewer_event", event="connected")
        t0 = time.monotonic()
        print("start:", ipc("start", client_id=CLIENT, owner=OWNER)["state"])
        state, last_hb, stop_sent = None, 0.0, False
        while time.monotonic() - t0 < 120:
            if time.monotonic() - last_hb > 3:
                ipc("heartbeat", client_id=CLIENT)
                last_hb = time.monotonic()
            st = ipc("status")
            if st["state"] != state:
                state = st["state"]
                sess = st.get("session") or {}
                print(f"{time.monotonic() - t0:6.1f}s {state} voice={json.dumps(sess.get('voice'))}")
            if state == "ACTIVE" and not stop_sent and time.monotonic() - t0 > 20:
                stop_audio = os.environ.get("STOP_AUDIO")   # e.g. a recorded/synthesised stop phrase
                print(f"{time.monotonic() - t0:6.1f}s playing the stop command into the mic"
                      f" ({stop_audio or 'dual tone'})")
                if stop_audio:
                    play(f"-i {stop_audio}", "stop-command")
                else:
                    tone("aevalsrc=exprs=0.25*sin(2*PI*1209*t)+0.25*sin(2*PI*1633*t)", 1.2, "stop-command")
                stop_sent = True
            if state in ("SAVED", "PARTIAL", "ERROR", "IDLE") and time.monotonic() - t0 > 3:
                print(json.dumps({"last_result": st.get("last_result"), "last_error": st.get("last_error")},
                                 indent=1))
                return 0 if state == "SAVED" else 1
            time.sleep(0.5)
        print("timeout; stopping")
        ipc("stop", client_id=CLIENT, reason="manual_stop", wait=True)
        return 1
    finally:
        ipc("viewer_event", event="disconnected")
        for p in (phone_mic, phone_spk):
            try:
                os.killpg(p.pid, 15)
            except ProcessLookupError:
                pass


if __name__ == "__main__":
    sys.exit(main())
