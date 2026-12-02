"""Remote ChatGPT Voice Recorder.

Packages:
  app.common      shared config, IPC and filesystem helpers (stdlib only)
  app.recorder    PulseAudio discovery, FFmpeg capture, validation, finalisation
  app.control     voice UI controllers and the spoken stop-command detector
  app.supervisor  session state machine, lease, recovery, local IPC server
  app.archive     authenticated gateway: entry page, status, archive, forward-auth

Everything except app.archive runs inside the browser container and uses the
Python standard library only.
"""

__version__ = "0.1.0"
