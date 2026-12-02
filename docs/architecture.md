# Architecture

## Services (compose.yaml)

| Service | Image | Networks | Publishes | Runs as |
|---|---|---|---|---|
| `caddy` | caddy 2.11.9 (digest-pinned) | proxy, egress | 80, 443 | caddy, `NET_BIND_SERVICE` only |
| `gateway` | voicerec-gateway (python 3.13 slim) | proxy (internal) | nothing | uid 10001 + group PGID, read-only rootfs, no caps |
| `browser` | voicerec-browser (LinuxServer Chromium + supervisor) | proxy, egress | nothing (UDP 59000 only with WebRTC) | s6 init as root, services as `abc` (PUID 1000) |

`proxy` is an internal network: the gateway has no internet route. Only Caddy publishes.
The viewer (`browser:3000`) is reachable only through Caddy's `forward_auth`.

## Browser container

Upstream services are unchanged. The derived image adds:

- `init-voicerec` (s6 oneshot, root, before the desktop starts). It creates `/run/voicerec`
  (private tmpfs: bridge token, extension copy), `/run/voicerec-ipc` (shared with the gateway,
  0750) and the data directories. It writes a per-boot bridge token and sets `CHROME_CLI`:
  the synthetic page or, after G0, chatgpt.com, plus the extension only in extension mode.
- `svc-voicerec` (s6 longrun, `abc`) runs `python3 -m app.supervisor`. It depends on
  `svc-pulseaudio`, and `umask 0027` keeps recordings group-readable only.
- `/etc/pulse/daemon.conf.d/90-voicerec.conf`: Selkies' null sinks run at 48 kHz.
- `/etc/chromium/policies/managed/voicerec.json`: microphone auto-allowed only for the
  loopback test page; no password saving, autofill or metrics.
- `voicerec-notify` hooks: `SELKIES_RUN_AFTER_CONNECT/DISCONNECT` report viewer state.

## Audio topology (verified in the pinned image)

```
phone mic ─Selkies pcmflux─> sink "input" ──> input.monitor ─┬─ remap "voicerec_mic" (default source)
                                                             │      └──> Chromium getUserMedia
                                                             ├──> recorder L  (user)
                                                             └──> stop detector (16 kHz mono)
Chromium playback ──> sink "output" (default sink) ──> output.monitor ─┬──> recorder R (assistant)
                                                                       └──> Selkies pcmflux ──> phone
```

At boot the default source is `output.monitor`. Without intervention a browser capture
records the assistant (cross-feed). The routing guard (`app/recorder/devices.py`) does the
following:

1. snapshots all non-browser captures **before** changing anything;
2. loads the stable alias `voicerec_mic` (module-remap-source on `input.monitor`). Selkies'
   own `SelkiesVirtualMic` comes and goes with the viewer, so the alias outlives it;
3. sets the default source to the alias. With no configured default, loading the alias
   already makes it PulseAudio's automatic default;
4. moves back every non-browser stream that followed the default, and always returns
   Selkies' capture to `output.monitor`. Otherwise the phone would hear itself instead of
   the assistant;
5. pins every browser capture onto the alias with an explicit move.

`analyse()` reports cross-feed (browser on the assistant monitor, or a loopback from the
assistant into the mic), a browser on the wrong source, browser playback outside the
recorded sink, recorder inputs that moved, and a viewer capture on the wrong source. It runs
before arming and every 2 s while active. Cross-feed stops the session (`cross_feed_detected`).
Nothing adds loopbacks or touches sinks.

## Recorder

One FFmpeg process per session (`app/recorder/ffmpeg.py`):

- two `pulse` inputs (`voicerec-recorder-mic`, `voicerec-recorder-assistant`), mono 48 kHz;
- `-itsoffset -T0 -copyts`: both inputs share the launch instant as their timeline origin;
- `aresample=async=1:min_hard_comp=0.05:first_pts=0` per channel. Gaps of 50 ms or more
  become silence and overlaps are trimmed. Soft compensation is off: it pitch-shifted audio
  by ~2% in tests;
- `join` → stereo (L = user, R = assistant) → FLAC s16 in 15 s Matroska segments + CSV list;
- a `framecrc` tap per raw input (flushed per packet). `ChannelTimeline` parses it live and
  derives readiness, startup alignment (first 3 s), gap/overlap events and stalls.

Stop is SIGINT (then SIGTERM, SIGKILL). Exit 255 after SIGINT counts as clean.

## Finalisation (`app/recorder/finalise.py`)

Every chunk gets ffprobe plus a full decode with sample counts. An unclosed or damaged segment
is salvaged by re-encoding its decodable part. A missing chunk becomes explicit silence and a
`missing_chunk` gap. Empty boundary segments are skipped. The chunks are concatenated and
re-encoded losslessly to `conversation.flac.partial`; the master's decoded sample count must
equal the sum of its parts before an fsync + atomic rename. Optional `listening.opus`
(mono, 64 kb/s). The session is `complete` only with no problems or gaps, a clean recorder
exit, |wallclock − recorded| ≤ 1 s, and a normal stop (spoken command or Stop button).
Otherwise it is `partial` (or `error` without audio).

## Supervisor

State machine (`app/supervisor/state.py`):

```
IDLE → CONNECTING → ARMING → ACTIVE → STOPPING → FINALISING → SAVED | PARTIAL | ERROR → IDLE
```

- One lease (client id + owner id from the gateway session). Start is idempotent for the same
  client; another client gets `busy`. Stop is idempotent.
- CONNECTING: routing guard; both viewer directions must be live (phone mic forwarded,
  phone receiving audio), retried for up to 20 s.
- ARMING: session directory `recordings/<date>/<uuid>/`, manifest, recorder ready (both
  channels settled), detector, then Voice start through the controller. Success requires a
  visible Voice state (extension), or awaits the owner (manual).
- ACTIVE checks: recorder health and stalls, routing every 2 s, browser capture seen,
  controller state (Voice ended, provider blocked, control lost), heartbeat grace (15 s),
  viewer grace (15 s), disk stop threshold, hard timeout (2 h). The manifest is flushed every 5 s.
- Recovery at boot: orphaned recorder/detector processes are stopped and abandoned sessions
  finalised as `partial` (`supervisor_restart`).
- Disk policy: warn < 20 GB, refuse start < 5 GB or below the projected 2 h need, stop < 2 GB.

IPC: JSON lines over `/run/voicerec-ipc/supervisor.sock` (0660): `status start stop heartbeat
viewer_event ack delete events devices`. SQLite (WAL, synchronous=FULL) holds the session index
and the event log. `manifest.json` (atomic writes) is the per-session source of truth.

## Control (`app/control/`)

- `manual` (default): the owner taps Voice in the viewer. The supervisor sees Chromium
  capture the mic (`capture_seen`) and infers Voice ended after 10 s without capture.
- `extension`: an MV3 extension (content script + service worker) reports UI flags to a
  loopback-only bridge (127.0.0.1:47811, per-boot token, extension origin only). It clicks
  exactly one visible button whose accessible label matches the profile, and fails closed on
  ambiguity, login/limit states, an unverified profile or a stale report. Success means a
  state change is observed, never just a click.
- Stop detectors listen to the mic monitor only: `tone` (Goertzel dual-tone, test signal) or
  `openwakeword` (ONNX, optional build), with an optional two-stage confirm and a refractory period.

## Gateway (`app/archive/`)

aiohttp. Single owner password (scrypt). `__Host-` cookie (Secure, HttpOnly, SameSite=Strict),
CSRF token + Origin check on every POST, per-IP and global login throttling, re-authentication
before delete, strict CSP (no inline script), `Referrer-Policy: same-origin`. Caddy's
`forward_auth` calls `/auth/verify` for every `/desktop/*` request: unauthenticated GET →
login redirect, WebSocket → 401, another owner holding the lease → 403. Status tones are
generated on the phone (Web Audio), so they never enter the recording. A wake lock keeps the
screen on. The viewer iframe is removed after each session, so the phone mic is not streamed
while idle.
