# Remote Voice Recorder

A single-owner tool, built to `docs/SPEC.md` (v1.0, 29 Nov 2026). The owner opens one
bookmarked page on an iPhone and taps **Start**. A remote Chromium on a VPS runs a Voice
conversation, and both sides are recorded continuously and separately: left channel = the
owner's microphone, right channel = the assistant. A spoken stop command, or the Stop button,
ends Voice and saves a verified lossless master to a private archive.

```
iPhone Safari ──HTTPS──> Caddy ──> gateway (login, status, Start/Stop, archive)
                            └─ /desktop/* ── forward_auth ──> Selkies viewer ─ Chromium (Voice page)
                                                                     │ PulseAudio
                                         input.monitor (phone mic) ──┼──> recorder (FFmpeg) ──> FLAC master
                                         output.monitor (assistant) ─┘    stop detector (mic only)
                                              supervisor: state machine, lease, recovery, SQLite, IPC
```

## Status: G0 is not cleared

OpenAI's terms may prohibit automated recording or UI control of consumer ChatGPT (spec §2,
gate **G0**). Until written permission exists, this build runs only against the bundled
**synthetic Voice endpoint** (`VOICEREC_TARGET=test`). The configuration refuses
`TARGET=chatgpt` unless `VOICEREC_G0_APPROVED=true`, and the control extension is never loaded
for ChatGPT without it. The ChatGPT UI profile ships unverified (`verified: false`).

What is verified, and how: [docs/test-evidence/2026-12-02.md](docs/test-evidence/2026-12-02.md).
In short, 62 automated tests pass, plus a full-stack session in the real pinned container
(extension-driven Voice start, isolated channels, spoken-stop, verified master, archive
download). **Not verified:** an actual iPhone (G1), VPS network, ChatGPT itself (G2, needs G0),
human-voice stop phrase, 75-minute endurance (G4).

## Quick start

```
make test                 # unit + integration tests in a pinned container (needs Docker)
make dev-up               # local stack on http://localhost:8765 (deploy/dev/README.md)
make dev-stack-test       # full recording session inside the real browser container
```

Production: [deploy/host/README.md](deploy/host/README.md) (VPS, firewall, VPN), then
[docs/runbook.md](docs/runbook.md).

Continuing the work (people or AI agents): start with [AGENTS.md](AGENTS.md), which covers the
current state, how to test, open gates and known traps.

## Repository

| Path | What |
|---|---|
| `compose.yaml`, `compose.webrtc.yaml`, `.env.example` | pinned services, private networks, volumes; optional WebRTC |
| `deploy/browser/` | derived LinuxServer Chromium image: s6 services, PulseAudio 48 kHz, Chromium policy |
| `deploy/gateway/`, `deploy/caddy/` | gateway image; HTTPS + forward_auth |
| `deploy/host/`, `deploy/dev/` | VPS setup and firewall; local dev stack |
| `upstream.lock` | image digests, package versions, licences, evaluated-not-used code |
| `app/supervisor/` | state machine, lease, recovery, SQLite, Unix-socket IPC |
| `app/recorder/` | device discovery/routing guard, FFmpeg wrapper, timing audit, validation, finalisation |
| `app/control/` | stop detectors, manual/extension controllers, loopback bridge, MV3 extension, test page |
| `app/archive/` | gateway: auth, status/Start/Stop API, archive, forward-auth |
| `tests/` | unit, PulseAudio integration, full-stack script, real `pactl` fixtures |
| `docs/` | architecture, decisions, runbook, test evidence, the spec |
