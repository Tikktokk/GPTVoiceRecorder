"""Session state machine (spec section 4).

IDLE -> CONNECTING -> ARMING -> ACTIVE -> STOPPING -> FINALISING -> SAVED -> IDLE
Any failure ends in ERROR or PARTIAL (with reason and recovery instructions).
SAVED / PARTIAL / ERROR are result states shown to the client until it starts
again or acknowledges; they behave like IDLE for a new start.
"""

from __future__ import annotations

from enum import Enum


class State(str, Enum):
    IDLE = "IDLE"
    CONNECTING = "CONNECTING"
    ARMING = "ARMING"
    ACTIVE = "ACTIVE"
    STOPPING = "STOPPING"
    FINALISING = "FINALISING"
    SAVED = "SAVED"
    PARTIAL = "PARTIAL"
    ERROR = "ERROR"


RESULT_STATES = {State.SAVED, State.PARTIAL, State.ERROR}
IDLE_LIKE = {State.IDLE} | RESULT_STATES
BUSY_STATES = {State.CONNECTING, State.ARMING, State.ACTIVE, State.STOPPING, State.FINALISING}

ALLOWED = {
    State.IDLE: {State.CONNECTING},
    State.CONNECTING: {State.ARMING, State.ERROR, State.IDLE},
    State.ARMING: {State.ACTIVE, State.STOPPING, State.ERROR},
    State.ACTIVE: {State.STOPPING},
    State.STOPPING: {State.FINALISING, State.ERROR},
    State.FINALISING: {State.SAVED, State.PARTIAL, State.ERROR},
    State.SAVED: {State.IDLE, State.CONNECTING},
    State.PARTIAL: {State.IDLE, State.CONNECTING},
    State.ERROR: {State.IDLE, State.CONNECTING},
}


class TransitionError(RuntimeError):
    pass


def check_transition(src: State, dst: State) -> None:
    if dst not in ALLOWED[src]:
        raise TransitionError(f"illegal transition {src.value} -> {dst.value}")


# Stop reasons. "Normal" stops may yield a complete recording; others are partial at best.
NORMAL_STOPS = {"voice_command", "manual_stop"}
STOP_REASONS = {
    "voice_command": "Spoken stop command",
    "manual_stop": "Stop button",
    "client_disconnected": "Phone stopped sending heartbeats (grace expired)",
    "viewer_disconnected": "Remote viewer disconnected (grace expired)",
    "hard_timeout": "Hard safety timeout reached",
    "disk_low": "Free disk space fell below the stop threshold",
    "recorder_failed": "Recorder process failed or a source stalled",
    "cross_feed_detected": "Browser microphone was routed to assistant output",
    "voice_ended": "Voice ended unexpectedly in the provider UI",
    "voice_ended_inferred": "Browser stopped capturing the microphone",
    "provider_blocked": "Login, usage limit or unexpected provider state",
    "control_lost": "Lost contact with the browser control extension",
    "detector_failed": "Stop-command detector failed",
    "arming_failed": "Session could not be armed",
    "supervisor_restart": "Supervisor restarted during the session",
    "shutdown": "Service shutdown",
}

RECOVERY_HINTS = {
    "client_disconnected": "Reopen the bookmark and press Start to begin a new recording.",
    "viewer_disconnected": "Reopen the bookmark and press Start to begin a new recording.",
    "disk_low": "Free disk space (archive: delete or back up old sessions), then start again.",
    "recorder_failed": "Check the status page diagnostics; restart the browser container if it repeats.",
    "cross_feed_detected": "Do not continue: verify audio routing (runbook: 'Audio isolation check').",
    "provider_blocked": "Open the viewer and resolve the login / limit message manually.",
    "control_lost": "Reload the provider tab in the viewer; check the extension is enabled.",
    "voice_ended": "Voice ended in the provider UI; start again if intended.",
    "voice_ended_inferred": "Voice appears to have ended; start again if intended.",
    "arming_failed": "See the error detail; fix the cause and press Start again.",
    "detector_failed": "Hands-free stop unavailable; use the Stop button. Check detector logs.",
    "supervisor_restart": "The partial recording was recovered. Start again if needed.",
}
