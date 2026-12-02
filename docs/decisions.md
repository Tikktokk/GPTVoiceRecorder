# Decisions

Each entry says what was decided, why, and what would change it.

**D1. LinuxServer Chromium + Selkies, derived image, upstream untouched.**
The spec prefers configuration over modification. One remote-desktop stack, pinned by digest.
The recorder runs as an extra s6 service in the same container, because it must share the
PulseAudio namespace. *Revisit if* an upstream update changes the sink names (`input`/`output`)
or the s6 layout. Device discovery fails closed (`mic_sink_missing`) rather than guessing.

**D2. Derek-Sykes/chatgpt-voice-speaker evaluated, no code used.**
Single commit, no licence, tested only on Windows Docker Desktop. Ideas adopted: an MV3
extension clicking labelled buttons, recording `input.monitor`, and openWakeWord. All code
here is original. *Revisit if* the repository gains a licence and Linux validation.

**D3. Record the mic sink monitor and the output sink monitor, not the browser's streams.**
These are exactly what the phone sends and hears. Separate FFmpeg inputs keep the channels
digitally isolated. Tests show < −150 dB of assistant tone in the user channel.

**D4. Stable mic alias + default-source management + routing guard.**
Boot default `output.monitor` is a cross-feed hazard. `SelkiesVirtualMic` disappears on viewer
disconnect. The alias survives, the default points at it, browser captures are pinned to it,
and the viewer's capture is kept on the assistant monitor. Found on the real container: with
no configured default, loading the alias moves streams immediately, so the guard snapshots
before any change (regression test `test_viewer_capture_survives_automatic_default_switch`).

**D5. Wallclock timeline, hard compensation only.**
Both inputs share `T0`. `aresample` inserts silence for gaps ≥ 50 ms and trims overlaps, so
relative timing is preserved and nothing is time-stretched. Soft compensation pitch-shifted
the audio by ~2%. PulseAudio timestamps converge during the first 1–2 s; that is reported as
`startup_alignment_s` and not as gaps.

**D6. 15 s FLAC/Matroska segments, lossless master re-encode, Opus listening copy.**
A crash loses at most the open segment, and Matroska is salvageable when truncated. The
master is FLAC s16 48 kHz stereo: at most the PCM rate (0.69 GB/h), typically about half
for speech. Chunks are kept until the owner's backup policy removes them.

**D7. Stop command: tone for tests, openWakeWord "hey jarvis" optional.**
The spec asks for a tested, distinctive phrase that listens to the mic only. openWakeWord 0.6.0
runs on Python 3.13 via ONNX (installed `--no-deps`, since `tflite-runtime` has no 3.13 wheels).
It detected synthetic "hey jarvis" at 0.99+ and stayed ≤ 0.001 on near-miss sentences. The
pretrained models are CC BY-NC-SA 4.0 (non-commercial). A custom phrase needs a trained
model. Human-voice-over-iPhone accuracy is G3 work. Onnxruntime telemetry is disabled.

**D8. Client-side status tones.**
Tones play on the phone (Web Audio and speech synthesis), never into the remote browser, so
acknowledgements cannot enter the assistant channel (spec §3.2).

**D9. Chromium `--no-sandbox` (upstream default): open security decision.**
LinuxServer's wrapper hardcodes `--no-sandbox`. Mitigations: one owner, no other sites,
`no-new-privileges`, no published browser ports, the profile on its own volume. Enabling the
sandbox needs user namespaces or seccomp changes and an upstream wrapper override, and is
untested. **The owner must accept or reject this before G5.**

**D10. Manual control by default; the extension is test-only until G0.**
A click is never treated as success, only an observed state change. The ChatGPT profile ships
`verified: false`, and the controller refuses an unverified profile. After G0, verify the
labels against the live UI (runbook) before enabling extension mode.

**D11. Single gateway, Caddy forward_auth for the viewer, no Selkies basic auth.**
One login protects pages, API, downloads, the viewer and its WebSocket. Selkies sharing,
collaboration, file transfer, printing, command channel, gamepad and webcam are disabled
and locked, and `SELKIES_ALLOWED_ORIGINS` is the public origin. The browser was tested to
reject a foreign-origin WebSocket with 403.

**D12. `Referrer-Policy: same-origin` (not `no-referrer`).**
With `no-referrer`, browsers send `Origin: null` on same-origin POSTs, which breaks the CSRF
origin check. Found in the in-app browser test; there is a unit test for it.

**D13. Chromium managed policy scoped to the test page.**
`AudioCaptureAllowedUrls` covers only `http://127.0.0.1:47811/`, so the synthetic endpoint
needs no prompt. ChatGPT's microphone permission is granted by the owner once, by hand (spec
§6 step 6). Password saving is off, so the profile never stores the account password.

**D14. Grok, transcription and TURN deferred** (spec §10). WebSocket transport is the
baseline. WebRTC is an override file (UDP 59000) to test in G1.
