# Handoff for AI agents and new contributors

Read this first. It says what exists, how to check it works, what is still open, and the
traps already found. Details live in the linked docs; this file does not repeat them.

Last updated: 2026-12-02, at commit `4ebbe63` plus this file.

## What this is

A single-owner "Remote ChatGPT Voice Recorder" built to [docs/SPEC.md](docs/SPEC.md) (v1.0).

- iPhone Safari → HTTPS → Caddy → a gateway (login, Start/Stop, archive), and through
  `forward_auth` to a Selkies viewer of a remote LinuxServer Chromium.
- A supervisor in the browser container records both sides of the Voice conversation from
  PulseAudio: left = owner's mic, right = assistant. Output is a 48 kHz FLAC master, plus an
  Opus listening copy.
- A spoken stop command (a test tone, or openWakeWord "hey jarvis") or the Stop button ends
  the session.

Read next, in order:

1. [docs/architecture.md](docs/architecture.md): services, audio topology, state machine, IPC.
2. [docs/decisions.md](docs/decisions.md): D1–D14, and why.
3. [docs/test-evidence/2026-12-02.md](docs/test-evidence/2026-12-02.md): what was verified,
   what was not, and the bugs found.
4. [docs/runbook.md](docs/runbook.md): operating it.

## Hard rules (from the spec, not optional)

- **Gate G0 is blocking.** OpenAI's terms may forbid automated recording or UI control of
  consumer ChatGPT. Until the owner has written permission:
  - use only the synthetic Voice page (`VOICEREC_TARGET=test`);
  - never set `VOICEREC_G0_APPROVED=true`;
  - never load the control extension against chatgpt.com;
  - never mark `app/control/profiles/chatgpt.json` as verified.

  The config enforces this (`app/common/config.py`). Do not weaken that check.
- No unofficial APIs, no bot-detection evasion, no CAPTCHA automation.
- Never store the ChatGPT password or MFA in automation. Password saving is disabled by
  Chromium policy.
- Never expose the viewer (3000/3001), the control bridge (47811), PulseAudio or debug ports.
  Only Caddy publishes ports.
- Pin every image by digest and every package by version. No `latest`. Record each pin and
  its licence in [upstream.lock](upstream.lock).
- `secrets/` and `data/` are git-ignored. Never commit them, and never print their contents.
  - `secrets/dev-owner-password` holds the local dev login (no trailing newline).
  - `secrets/owner_password_hash` is its scrypt hash.
- Commit or push only when the owner asks. Nothing has been pushed; there is no remote yet.

## Current state

Done, and tested locally with synthetic input:

- the full stack (Caddy, gateway, browser image) builds and runs on Docker Desktop (arm64);
- recording, channel isolation, timing audit, finalisation, salvage and re-finalisation;
- the gateway's auth, CSRF and Origin checks, and forward_auth on the viewer and its
  WebSocket;
- the routing guard, verified against real `pactl` output from the pinned image;
- the extension-driven Voice start on the test page;
- the tone stop and the synthetic "hey jarvis" stop.

Not done or not verified. The gate table in the test evidence is the authoritative list.

| Gate | Open item |
|---|---|
| G0 | written permission. Blocks all ChatGPT use |
| G1 | real iPhone Safari (mic and autoplay inside the iframe), Wi-Fi and cellular, wake lock, VPS (amd64) build, WebRTC |
| G2 | ChatGPT Voice from the VPS (after G0) |
| G3 | 10 warm starts ≤ 10 s; human-voice stop phrase accuracy; verifying the ChatGPT UI profile |
| G4 | 75-minute endurance; CPU and memory on the VPS |
| G5 | security review; backup and restore drill; the owner's decision on D9 (Chromium `--no-sandbox`); a network check that onnxruntime telemetry is really off |

Never tested: a desktop browser with a real microphone. The in-app browser used so far had
none, so it got only as far as the expected refusal ("the viewer is not forwarding the phone
microphone").

## How to test

Needs Docker. Run everything from the repository root. Use `make`: zsh does not word-split
`$DC`-style variables, so pasted multi-word `docker compose` variables break.

| Level | Command | Expected |
|---|---|---|
| 1. Unit and integration | `make test` (~1 min) | **62 passed**: gateway 17, bridge 7, core 27, finalise 6, PulseAudio integration 5 |
| 2. Full stack, no microphone | `make dev-up`, wait ~40 s until `docker compose ps` shows healthy, then `make dev-stack-test` | states CONNECTING → ARMING → ACTIVE (~4 s) → SAVED, `"status": "complete"`, Voice start verified by the extension |
| 3. By hand | http://localhost:8765, log in with `secrets/dev-owner-password`, Start with headphones | the test page echoes the mic after 1 s and beeps every 4 s; the FLAC in the archive has L = you, R = echo |
| 4. iPhone | VPS with a real domain: [deploy/host/README.md](deploy/host/README.md), then the runbook | the G1 checks |

Notes:

- `make test` runs in the `voicerec-test` image, with the repository mounted **read-only** at
  `/src`. Tests must write only to `tmp_path`.
- `make unit` and `make integration` run one half of the suite.
- The dev stack is in `deploy/dev/` (loopback port 8765, no TLS, insecure dev cookies, data in
  `./data/dev`). On a fresh checkout, first run:
  - `mkdir -p data/dev/{profile,recordings,state,gateway} && chmod 0777 data/dev/gateway`;
  - `make passwd`.
- To try the wake word, run `VOICEREC_WAKEWORD_BUILD=1 VOICEREC_DETECTOR=openwakeword make
  dev-up`. To make the stack test speak a recorded phrase, set `STOP_AUDIO=/path/in/container.wav`.
- Stop the dev stack with `make dev-down`. It keeps `./data/dev`.
- After any change to routing, the image or Selkies, repeat levels 1 and 2. Then follow the
  runbook's "Audio isolation check".

## Code map

| Area | Files |
|---|---|
| Config and the G0 gate | `app/common/config.py`: every `VOICEREC_*` variable; `Settings.from_env()` |
| Supervisor | `app/supervisor/service.py` (orchestration), `state.py` (state machine), `recovery.py`, `storage.py` (disk policy), `store.py` (SQLite), `notify.py` (the `voicerec-notify` CLI) |
| IPC | `app/common/ipc.py`: JSON lines over `/run/voicerec-ipc/supervisor.sock` |
| Audio routing | `app/recorder/devices.py`: `analyse()` and `ensure_mic_routing()` (the routing guard) |
| Recorder | `app/recorder/ffmpeg.py`, `timing.py` (framecrc timeline), `validate.py`, `finalise.py`, `refinalise.py` (CLI), `manifest.py` |
| Control | `app/control/controllers.py` (manual or extension), `bridge.py` (loopback, also serves the test page), `detectors.py` (tone, openWakeWord), `extension/` (MV3), `profiles/*.json`, `testvoice/index.html` |
| Gateway | `app/archive/web.py` (routes, CSRF, forward_auth), `auth.py`, `catalog.py`, `templates.py`, `static/recorder.js` |
| Browser image | `deploy/browser/Dockerfile`, `root/etc/s6-overlay/s6-rc.d/{init-voicerec,svc-voicerec}`, `root/etc/pulse/daemon.conf.d/`, `root/etc/chromium/policies/managed/voicerec.json` |
| Ingress | `deploy/caddy/Caddyfile`, `compose.yaml`, `compose.webrtc.yaml`, `deploy/dev/` |
| Tests | `tests/unit/*`; `tests/integration/test_session_e2e.py` with `tests/pulse_harness.py` (a real PulseAudio server); `tests/stack/stack_session.py` (runs inside the browser container); `tests/fixtures/pactl/` (real `pactl` output from the pinned image) |

## Traps already found (do not reintroduce)

1. **PulseAudio automatic default.** On a fresh container there is no configured default
   source. Loading the `voicerec_mic` alias then makes it the default at once, and moves
   Selkies' capture of `output.monitor` onto the mic. The guard snapshots before any change
   and moves the viewer capture back. Covered by
   `test_viewer_capture_survives_automatic_default_switch`.
2. **`CHROME_CLI` must be world-readable.** `init-voicerec` runs as root, so it uses
   `umask 022` plus `chmod 0644`. With 0600, Selkies starts without audio sinks.
3. **`Referrer-Policy` must be `same-origin`.** With `no-referrer`, browsers send
   `Origin: null` on POST, and every login fails the CSRF check. Covered by a unit test.
4. **`FramecrcTail.poll()` is locked.** It is called from the event loop and from a worker
   thread. Without the lock, packets are double-counted and cause false overlap events.
5. **Timing.** PulseAudio timestamps take 1–2 s to converge. The first 3 s are reported as
   `startup_alignment_s`, not as gaps. Keep `aresample` on hard compensation only: soft
   compensation pitch-shifted the audio by ~2%.
6. **Empty last segment.** FFmpeg writes a zero-length segment when the stop lands on a
   boundary. Finalise marks it `empty` and does not count it as a problem.
7. **Wake word.**
   - openWakeWord must be 0.6.0, installed with `--no-deps`: pip otherwise resolves 0.4.0,
     which has a different API, and tflite has no Python 3.13 wheels.
   - The pretrained models are CC BY-NC-SA 4.0 (non-commercial use only).
   - A constant pure sine under the phrase lowers its score to 0.3–0.8. That is why the stack
     test silences its stand-in voice at 18 s.
8. **Dockerfile `chmod`** is scoped to `/opt/voicerec/app`. Running it over the venv follows
   the `python3` symlink and strips the system interpreter's exec bit.
9. **Selkies settings** are `SELKIES_<NAME>` variables; a `|locked` suffix stops the client
   changing them. Their names were read from Selkies 2.2.1's settings table. Re-check them
   after any image update.
10. **`--load-extension`** needs `--disable-features=DisableLoadExtensionCommandLineSwitch`
    in Chromium 156 (set in `init-voicerec`).

## Conventions

- Record a decision as a new `Dn` entry in `docs/decisions.md`.
- Record a test campaign in `docs/test-evidence/<date>.md`, using the spec's status codes.
- When you add or change a dependency or image, update `upstream.lock` (version, digest,
  licence).
- Failure handling fails closed. A click never counts as success; only an observed state
  change does. Never upgrade a recording's status after the fact.
- Logs contain lifecycle events only, never audio or transcripts.
