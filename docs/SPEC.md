# Remote ChatGPT Voice Recorder — Build Specification

**Version:** 1.0 · 29 November 2026 · Design and feasibility specification, not a tested deployment

**Scope:** Single-user personal tool hosted on a Hostinger Linux VPS, using the real ChatGPT consumer website and the owner's existing Plus account. Prefer existing software, configuration and small adapters over forks or a new media stack.

## 1. Objective and user experience

Record complete, natural, two-way AI voice conversations while using an iPhone and Bluetooth headphones. Preserve the consumer ChatGPT experience and account history without paying separate AI API charges. No laptop, OBS, telephone network, native iOS app or custom AI model is required during normal use.

Normal workflow after one-time setup:

1. Open a private bookmarked HTTPS website in Safari.

2. Tap Start once if required by Safari; grant permissions during initial setup. A tap-free start is desirable, not mandatory.

3. Hear a short ready confirmation. ChatGPT Voice is active and both audio channels are being captured.

4. Talk naturally, including interrupting the assistant. Leave Safari visible and the screen awake; no further screen interaction during a healthy session.

5. Say a distinctive stop command; hear confirmation only after the recording is durably saved and the remote voice session has stopped.

6. Later, access the private recording archive from any authorised device. The original chat remains in the ChatGPT account when normal product settings permit it.

Exceptions: initial login, MFA, expired sessions, microphone permission changes, usage limits and service failures may require manual intervention. Never silently start a replacement conversation.

## 2. Scope and release gates

- MUST: actual ChatGPT Voice, existing Plus account, both audio directions, hands-free conversation and termination after initial activation, one-hour sessions, private durable recordings, secure remote access.

- SHOULD: startup within 10 seconds in a warm session, clear audible status, separate speaker channels, recoverable recordings, simple archive and low operational maintenance.

- COULD: transcription, search, automatic off-site sync, Grok adapter, tap-free startup and local backup audio.

- OUT: public/multi-user service, model hosting, phone/SIP calls, unattended account login, usage-limit workarounds, unofficial ChatGPT APIs, native iOS development and background/locked-screen guarantees.

**G0 — provider permission (blocking):** OpenAI's EEA consumer terms prohibit automatic/programmatic extraction of output [S1]. Its service terms also limit use and redistribution of ChatGPT voice output [S2]. A private audio recorder is not necessarily exempt. Obtain explicit clarification permitting this particular automated recording and UI-control workflow before enabling it against ChatGPT. No publication or sharing of voice files is planned. Until resolved, build/test with synthetic audio or an authorised test voice endpoint; ordinary manual remote access is a separate capability. If permission is refused, do not deploy the consumer recorder; use the official paid voice API under its applicable terms or abandon this feature. The API fallback is not equivalent to the consumer product.

## 3. Architecture

    iPhone Safari (mic + headphones, foreground)

          ⇅ authenticated HTTPS / WebRTC (WebSocket fallback)

    Hostinger VPS: reverse proxy → Selkies viewer and remote desktop

          ⇅ decoded microphone and speaker audio

    Virtual PulseAudio-compatible devices ←→ Chromium → [chatgpt.com](http://chatgpt.com)

          │ microphone source + speaker sink monitor

          ├── local command detector / browser-control adapter

          └── session supervisor → FFmpeg → private recording archive

The VPS is a remote computer, not a reverse proxy of [chatgpt.com](http://chatgpt.com). Chromium runs a real graphical session on a virtual display, logs in normally and connects directly to ChatGPT. Safari receives the remote desktop and sound and forwards microphone audio. No consumer account credentials are sent to a custom API. The remote browser, not Safari, requests microphone access from ChatGPT.

Both media paths matter: phone↔VPS and VPS↔ChatGPT. Model behaviour should be similar when the same voice/model is selected, but the extra codec, latency and audio processing can alter interaction quality. The server recording is of received mic audio and rendered remote browser output, not necessarily the exact sound delivered to the headphones.

### 3.1 Component selection and reuse

| Component | Preferred implementation | Change policy |

|---|---|---|

| Browser/remote desktop | LinuxServer Chromium image with Selkies [S3] | Pin tested image digest; configure first |

| Transport | Selkies [S4–S6] | WebRTC preferred; WebSocket baseline/fallback |

| Audio | Existing PulseAudio-compatible server in browser environment | Discover existing source/sink; no second sound daemon unless required |

| Wake/control | Derek-Sykes/chatgpt-voice-speaker [S7] | Evaluate existing stack and reuse reviewed controller/extension and wake detector if compatible |

| Recording | FFmpeg and ffprobe [S8–S10] | Standard tools; thin process wrapper |

| Supervisor | Small Python service, SQLite, local IPC | New code only for missing lifecycle functions |

| Ingress | Existing trusted HTTPS reverse proxy or Caddy | Configuration; private access preferred |

| Archive | Filesystem + SQLite; minimal authenticated page | No public file listing; no media framework |

Do not install two competing remote desktop stacks. First compare the Voice Speaker repository's actual pinned image, audio topology, viewer, dependencies and license to LinuxServer Chromium. If its bundled viewer works on iPhone and can be secured, use it as the base instead of replacing it with Selkies. Otherwise use LinuxServer Chromium/Selkies and adapt only the reviewed compatible controller pieces. Keep an upstream commit, patches and image digests in a version manifest. The repository is experimental and its published validation is not a native Linux VPS/iPhone test. Audit code, extension permissions, dependencies and wake-model licensing before adding account credentials.

### 3.2 Audio isolation

Discover exact devices inside the same sound-server namespace with `pactl info`, `pactl list short sources`, `pactl list short sinks`, `pactl list source-outputs` and `pactl list sink-inputs`. Use the existing forwarding source as the browser mic and route Chromium playback to a dedicated output sink whose monitor is also available to the recorder. If the existing viewer needs the default sink, preserve that topology; isolate other applications and disable notification sounds instead of adding unnecessary loopbacks.

Record the mic source and speaker monitor separately. Never route the output monitor into the ChatGPT microphone. Avoid playing command acknowledgements into the captured assistant channel; if unavoidable, tag them as local system audio. Verify browser mic selection, mute behaviour and viewer playback with independent tones. Device names are discovered, not hardcoded from another installation. A missing source or a failed recorder must block the ready signal.

## 4. Functional and lifecycle requirements

| ID | Requirement |

|---|---|

| F01 | Authenticated private entry page or stock viewer; one active owner/session only. |

| F02 | Persistent browser profile; owner performs login and MFA manually. |

| F03 | Initial activation enables both media directions, requests wake lock if available and arms a session. |

| F04 | Validate viewer/mic connectivity and start recorder before starting permitted Voice UI. Verify visible Voice state; do not infer success solely from a click. |

| F05 | Capture both channels continuously, preserving silence and relative timing; no voice-activity trimming. |

| F06 | Local stop recognition listens to the mic only. Use a tested distinctive wake phrase/command and optional spoken confirmation. |

| F07 | Stop is idempotent: finish voice, close recorder, verify output, persist status and acknowledge. A manual emergency stop remains available. |

| F08 | Detect disconnect, recorder death, disk exhaustion, login/limit errors and unexpected Voice termination. Save partial recordings and report failure. |

| F09 | Archive lists date, duration, status and downloads; owner can delete recordings. No automatic transcript extraction from ChatGPT. |

| F10 | No idle recording or indefinite unattended mic streaming; disarm and release capture after stop or timeout. |

State machine: `IDLE → CONNECTING → ARMING → ACTIVE → STOPPING → FINALISING → SAVED → IDLE`. Any failure enters `ERROR` or `PARTIAL`, with reason and recovery instructions. Only one writer/session lease is allowed. Duplicate start/stop requests must not duplicate recordings. On startup recover abandoned session directories and mark them interrupted; never auto-restart ChatGPT Voice without the owner's action.

Start control: prefer one initial user gesture and existing visible UI controls; only add browser automation when G0 allows it. Use the existing controller's state checks where feasible. On ambiguous UI, unexpected page, login prompt or limit message, fail closed. No hidden provider endpoints, bot-evasion measures or CAPTCHA automation.

Stop control: evaluate existing wake-word models first; the project currently documents Hey Jarvis/Alexa phrases. Do not assume custom phrases can be recognised without additional models. Commands may reach ChatGPT too; accept this for the MVP if testing shows it is harmless. Do not add audio buffering/muting unless required, since it can clip speech and increase latency. The detector must not listen to assistant output. A distinct two-stage command is preferred if false stops occur. If voice termination cannot be made reliable, the hands-free requirement is unmet; a manual stop is a recovery control, not a substitute.

Disconnect: proposed 15-second grace interval, then terminate remote Voice if possible, stop capture, save partial status. No claim of seamless reconnection. A returning client explicitly starts again. Allow a two-hour hard safety timeout (configurable and subject to normal provider limits); never rotate sessions to evade limits.

## 5. Recording and data specification

Capture two mono channels in a common timebase, nominal 48 kHz, 16-bit, left=user and right=assistant. Convert actual source formats as needed; upsampling does not create missing detail. Keep isolated channels as the master and derive an optional mixed listening file. No video recording.

Use a continuous FFmpeg process with 15-second Matroska audio segments containing lossless FLAC. A single stereo master avoids tripling storage. Maintain continuous sample timing and measure drift; independent live PulseAudio inputs may need timestamp-aware resampling and silence insertion, not just a naive channel merge. Explicitly mark any missing media. Prefer recovery of closed segments rather than relying on one hour-long file being properly finalised after a crash.

    /srv/voice-recorder/recordings/&lt;UTC-date&gt;/&lt;session-uuid&gt;/

        manifest.json

        chunks/000000.mka

        chunks/000001.mka

        conversation.flac     # stereo final master

        listening.opus        # optional mixed copy

Manifest: schema version, UUID, UTC start/end, status, stop reason, actual source names, sample rate, channel mapping, per-segment duration/checksum, gap events, versions, final file hash and byte size. Store metadata without credentials or raw transcript. Show local time in UI. Use atomic manifest writes and durable commits. Validate chunks with ffprobe and decode checks; finalise via concat/remux or re-encode losslessly if required. Verify final duration, channels and sample continuity before declaring success. Keep chunks until final master passes validation and backup policy is satisfied. A crash may lose the open segment (target ≤15 seconds plus buffered data); record the actual loss.

Archive supports authenticated range/download requests, safe UUID lookup, no path traversal, deletion with confirmation and storage accounting. Use SQLite only for metadata; audio files stay on disk. Optional transcription is a separate later feature, using authorised local processing of saved audio rather than scraping provider data.

### 5.1 Capacity and resource assumptions

Uncompressed 48 kHz × 16 bits × 2 channels = 1.536 Mbit/s = 691.2 MB/hour (decimal units). At one hour/day: 20.736 GB per 30 days. Lossless FLAC size is content-dependent; budget against PCM until measured. Optional mixed Opus at 64 kbit/s = 28.8 MB/hour before overhead. Finalisation can briefly require another full-size copy.

Start with Hostinger KVM 2: 2 vCPU, 8 GB RAM, 100 GB nominal disk, 8 TB bandwidth per published limits [S11]; verify actual plan, free space and sustained CPU allowance. No GPU or local LLM. KVM 1 is a possible optimisation only after load testing. Choose a nearby European region with low measured latency, not solely geographical proximity.

Proposed storage policy: warn below 20 GB free; reject new sessions below 5 GB or when projected session+finalisation space exceeds available capacity; stop safely below 2 GB. Owner-selectable retention; no silent automatic deletion. Back up to encrypted separate storage. At 2 Mbit/s remote desktop video alone consumes about 0.9 GB/hour; reduce frame rate/resolution or disable video after startup only if audio and UI control remain functional. Measure combined bandwidth and CPU in practice.

## 6. Hostinger deployment and security

Use Ubuntu 24.04 LTS (proposed), Docker Compose, dedicated non-root service accounts where supported, persistent profile/recording volumes and restricted service networks. Prefer a private VPN (e.g. WireGuard/Tailscale) with valid HTTPS on the iPhone. VPN activation can be persistent; otherwise require an authenticated public HTTPS gateway with secure session cookies, CSRF protection, rate limits and reauthentication. Protect viewer and archive including WebSocket upgrade paths. Never expose a stock unauthenticated browser viewer or browser debugging/control port. The viewer grants access to a signed-in account, not just audio.

Deployment sequence:

1. Provision VPS; enable SSH keys, disable password/root SSH where appropriate, patch OS, configure Hostinger and host firewalls, confirm backup capacity.

2. Pin and audit chosen container and repository commit. Mount persistent profile and separate archive, protect secrets with restrictive file permissions, configure restart policies and log rotation. Never mount Docker socket or expose PulseAudio TCP publicly.

3. Bind viewer HTTP to loopback or internal Docker network; terminate trusted HTTPS at the reverse proxy. For LinuxServer, internal ports 3000/3001 are HTTP/HTTPS respectively \[S3\]. Use VPN/authenticated access, not just its default basic auth. Review required container capabilities; no blanket privileged mode or disabled sandbox without an explicit security decision.

4. Configure microphone/audio enabled and startup behaviour with the tested image's settings. LinuxServer reference includes `SELKIES_MICROPHONE_ENABLED`, `SELKIES_MICROPHONE_ON_START`, `SELKIES_AUDIO_ON_START` \[S4\]. Test Safari activation/permissions. Disable unused sharing, clipboard, webcam, file transfer, gamepad and command interfaces where supported.

5. Baseline using WebSocket transport. For current Selkies WebRTC mode, test `SELKIES_MODE=webrtc`, `SELKIES_WEBRTC_UDP_MUX_PORT=59000` and correct `SELKIES_WEBRTC_PUBLIC_IP` where required \[S5\]. Map UDP 59000 unchanged, allow only necessary firewall access and verify selected ICE path. For VPN use the reachable VPN address instead. Reverse proxy alone does not relay WebRTC media. Add TURN only if testing requires it; use authenticated relay and restricted allocations. Do not assume all upstream versions accept these variables.

6. Perform synthetic audio and session tests; only after G0 approval, owner signs into ChatGPT and permits mic access. Do not store password/MFA codes in automation or backups of code. Test actual Voice manually before enabling any controller.

7. Add recorder/supervisor through local IPC and shared audio access. Prefer a small derived image or upstream-supported custom startup mechanism over modifying upstream core. Verify non-root ownership, health checks and graceful shutdown.

8. Add archive and status UI only after feasibility passes. Document one-command startup, shutdown, backup, restoration and update/rollback.

Keep browser profile separate from recordings. Encrypt off-site backups; profile contains bearer-equivalent credentials. Do not send logs/audio to external telemetry. Treat recordings as private data, including incidental third-party speech; obtain necessary consent. Revoke access on device loss. No public sharing links. Update browser/security patches regularly using staging and a known-good digest rollback; do not run unpinned production latest tags.

## 7. Assumption register and verification gates

Status codes: D = documented capability, not integration-tested; C = calculated; L = tested locally with synthetic input; U = unresolved, requires target test. All thresholds are proposed acceptance criteria, not measurements.

| ID | Assumption / current evidence | Falsification test and response |

|---|---|---|

| A01 | Consumer recording/automation permitted: U; terms present a material blocker [S1–S2]. | G0: written clarification; if not permitted, stop consumer integration. |

| A02 | Remote browser Voice available under Plus: D for web Voice [S12], U for VPS. | G2: manual owner login and Voice test from VPS; stop if unsupported or blocked. |

| A03 | Viewer supports iPhone bidirectional audio: D capability [S3–S6], U integration. | G1: actual iPhone Safari + headphones, both Wi-Fi and cellular, independent tone/voice checks. |

| A04 | Existing wake/control project reusable: D for features, U compatibility [S7]. | G1/G3: audit licenses, run upstream tests on Linux, exercise dummy UI; adapt small pieces or reject dependency. |

| A05 | Both sources accessible and isolated: U. | G1: separate tones and simultaneous speech, no direct digital cross-feed; inspect routing. |

| A06 | Warm start ≤10 s and ≤1 tap: U. | G3: 10 starts after initial setup; at least 9 within 10 s, no extra taps. |

| A07 | Foreground Safari stays awake: D API [S13], U device behaviour. | G1: 75 min on actual phone, wake lock and charger; if unavailable set Auto-Lock Never where supported. |

| A08 | Conversation comparable to native app: U. | G2: paired A/B tests on same model/voice/headset/network; latency and interruption targets below. |

| A09 | Segment capture supports recovery: L for synthetic mux/decode, U for live capture/crash. | G1/G4: actual sources, forced process kills, verify closed chunks and loss bounds. |

| A10 | KVM 2 capacity sufficient: D specs, C storage, U load. | G4: 75-minute session plus finalisation, no OOM/throttling, resource targets below. |

| A11 | No API charge for ordinary consumer use: D concept, U plan/session availability. | G2: use normal account, verify limits and selected voice; no bypass or automatic renewal of limits. |

| A12 | Hands-free stop reliable: U. | G3: 20 command attempts, 19 successes minimum, no false stop during 2 hours of varied speech; otherwise revise detector. |

| A13 | One-hour archive accurate: U. | G4: compare elapsed time and independent markers; detect drift/gaps, do not conceal missing audio. |

| A14 | Private remote access secure: U. | G1/G5: unauthenticated HTTPS, WebSocket, control and download attempts denied; inspect open ports and backups. |

### 7.1 Checks actually performed during specification

- Source review: upstream documentation confirms audio forwarding, transport configuration, browser image and wake/control functionality; does not establish combined iPhone/VPS compatibility. The Voice Speaker project explicitly reports Windows/Docker testing and localhost-only default exposure \[S7\].

- Local FFmpeg 7.1.5 test: generated 61 seconds of independent 440/880 Hz mono tones at 48 kHz and merged them to stereo. Standalone segmented FLAC decoded but ffprobe reported missing duration for four chunks and misleading 61-second metadata for the final chunk. Repeated with FLAC inside Matroska: five chunks decoded, each had two channels and 48 kHz, durations 15.072 / 14.976 / 14.976 / 14.976 / 1.000 seconds (sum 61.000). This supports selecting Matroska segments. Channel isolation, live-clock drift, crashes and concatenation were not tested by this experiment.

- Calculated capacity independently from sample rate, bit depth and channel count as in §5.1. No Hostinger benchmark, Docker deployment, live ChatGPT session, Safari test or provider permission has been obtained.

## 8. Test plan and acceptance criteria

Use synthetic tones, a local echo/test page or an authorised test endpoint before G0. For live tests after G0 use the owner's account only. Record exact iOS, browser, image, commit, network, headset, model/voice, date and results; keep test artefacts private.

| Gate / test | Procedure | Proposed pass criterion |

|---|---|---|

| G1 / T01 media | Connect iPhone, play distinct 440/880 Hz tones through each direction, then normal speech. | Both directions intelligible; no digital loopback or missing channel. |

| G1 / T02 network | Wi-Fi and cellular; verify ICE stats; test UDP-blocked fallback. | Stable media on intended networks; no insecure fallback. |

| G1 / T03 foreground | Run synthetic session 75 min with actual headphones and wake lock. | No screen interaction or unwanted auto-lock; no audio loss. |

| G2 / T04 native A/B | Alternate native app and remote browser; at least 20 comparable prompts each, including interruptions. Measure speech-end-to-first-audio and interruption-to-silence using local observations. | Additional median latency ≤300 ms, additional p95 ≤750 ms; interruptions remain usable; owner accepts voice quality and response usefulness. |

| G3 / T05 startup | 10 warm launches; cold start separately; test expired login and denied mic. | ≥9/10 warm starts ≤10 s, ≤1 tap; failures explicit, no false ready. |

| G3 / T06 command | 20 intended stops; two hours of ordinary speech, including command-like words and assistant speech. | ≥19/20 intended stops; zero false stops; stop verified within 5 s, durable acknowledgement within 30 s. |

| G4 / T07 archive | 75 min with timed markers at start/end and intervals, overlapping speech. Decode final file, inspect channels. | Both tracks, duration within 1 s of captured timeline; relative drift ≤100 ms/hour, no unexplained gaps; explicit partial status otherwise. |

| G4 / T08 recovery | Kill recorder/container, disconnect network, simulate low disk, restart VPS; use synthetic media. | Closed chunks recover; no overwrite, orphan voice or corrupt file labelled complete; target loss ≤15 s plus measured buffering. |

| G4 / T09 performance | Sample CPU/RAM/disk/network every 5 s during 75 min and finalisation. | No OOM, sustained throttling or backlog; steady-state CPU p95 &lt;70% of allocated capacity, RAM &lt;75%; adjust plan if needed. |

| G5 / T10 security | Scan ports, test unauthenticated archive/viewer/control, second client, malicious file path, backup/restore. | No unauthorised access; single-owner lease enforced; restore validated. |

| G5 / T11 limits | Exercise simulated usage-limit and login states, and naturally encountered limits after G0. | Capture stops safely; no bypass, misleading ready or automatic account switch. |

Go/no-go sequence: G0 permission; G1 secure synthetic feasibility; G2 actual Voice and quality; G3 hands-free lifecycle; G4 endurance/recovery; G5 production hardening. G1 can run before G0 with synthetic audio. Do not build a polished UI or buy a larger VPS before G1/G2 demonstrate viability. If remote conversation quality fails, first isolate phone↔VPS latency, headset profile, codec and VPS↔provider latency; if still unacceptable, reject architecture rather than promise equivalence.

## 9. Implementation deliverables and operations

Proposed repository layout:

    compose.yaml             # pinned services, networks, volumes

    .env.example             # placeholders only

    deploy/                  # proxy, firewall and setup instructions

    upstream.lock            # commits, image digests, dependency licenses

    app/supervisor/          # state machine, lease, recovery, local IPC

    app/recorder/            # device discovery, FFmpeg wrapper, validation

    app/control/             # optional reviewed wake/UI adapter

    app/archive/             # authenticated status and downloads

    tests/                   # synthetic media, lifecycle, security fixtures

    docs/                    # runbook, test evidence, decisions, rollback

Milestones: M1 secure stock viewer + audio proof; M2 approved manual Voice A/B; M3 recorder and recoverable archive; M4 spoken control and simplified page; M5 endurance/security/restore. Deliver a working deployment, source, reproducible configuration, version inventory, test results and operator runbook. This document defines those deliverables; it is not their implementation.

Runbook must cover normal start/stop, permission setup, manual login, emergency stop, disk-full recovery, disconnected phone, provider limit, corrupt chunk, browser update, restore and deletion. Monitor recorder health, active lease age, source existence, free disk, CPU/memory, dropped media and backup age; do not log conversation content. A local audible error should be attempted if the client still receives audio. If connectivity is lost, no acknowledgement is possible; archive shows partial state on return.

## 10. Decisions and unresolved inputs

Accepted from user: Hostinger, actual consumer ChatGPT preferred to API, iPhone Safari can remain visible, initial interaction acceptable, no further routine phone interaction, preserve both sides, prefer minimal changes to existing software.

Proposed (not user-confirmed): KVM 2, Ubuntu 24.04, European region, private VPN, 48 kHz stereo FLAC master, 15-second segments, one owner, retention thresholds and numerical acceptance targets. Confirm actual Hostinger plan, OS, region, domain/VPN preference, iPhone/iOS and headset model before provisioning. Grok is deferred; a separate compatibility/terms review is required before adding it. Transcription is optional, not part of the essential recording requirement.

**Principal blockers:** provider permission; real VPS/iPhone audio and Voice availability; browser automation stability; and measured conversation quality. Hosting a one-hour recording is not the principal risk. Do not represent this specification as a validated implementation.

## 11. References (reviewed 29 November 2026)

- \[S1\] OpenAI Europe Terms of Use: [https://openai.com/policies/eu-terms-of-use/](https://openai.com/policies/eu-terms-of-use/)

- \[S2\] OpenAI Service Terms: [https://openai.com/policies/service-terms/](https://openai.com/policies/service-terms/)

- \[S3\] LinuxServer Chromium image: [https://docs.linuxserver.io/images/docker-chromium/](https://docs.linuxserver.io/images/docker-chromium/)

- \[S4\] LinuxServer Selkies configuration: [https://docs.linuxserver.io/selkies/user-guide/configuration/](https://docs.linuxserver.io/selkies/user-guide/configuration/)

- \[S5\] LinuxServer WebRTC transport: [https://docs.linuxserver.io/selkies/user-guide/webrtc/](https://docs.linuxserver.io/selkies/user-guide/webrtc/)

- \[S6\] LinuxServer web client: [https://docs.linuxserver.io/selkies/user-guide/web-client/](https://docs.linuxserver.io/selkies/user-guide/web-client/)

- \[S7\] ChatGPT Voice Speaker: [https://github.com/Derek-Sykes/chatgpt-voice-speaker](https://github.com/Derek-Sykes/chatgpt-voice-speaker)

- \[S8\] FFmpeg documentation: [https://ffmpeg.org/ffmpeg.html](https://ffmpeg.org/ffmpeg.html)

- \[S9\] FFmpeg formats: [https://ffmpeg.org/ffmpeg-formats.html](https://ffmpeg.org/ffmpeg-formats.html)

- \[S10\] FFprobe documentation: [https://ffmpeg.org/ffprobe.html](https://ffmpeg.org/ffprobe.html)

- \[S11\] Hostinger VPS limits: [https://www.hostinger.com/support/6976044-parameters-and-limits-of-hosting-plans-in-hostinger/](https://www.hostinger.com/support/6976044-parameters-and-limits-of-hosting-plans-in-hostinger/)

- \[S12\] ChatGPT Voice documentation: [https://help.openai.com/en/articles/20001274-chatgpt-voice](https://help.openai.com/en/articles/20001274-chatgpt-voice)

- \[S13\] MDN Screen Wake Lock: [https://developer.mozilla.org/en-US/docs/Web/API/Screen\_Wake\_Lock\_API](https://developer.mozilla.org/en-US/docs/Web/API/Screen_Wake_Lock_API)

- \[S14\] LinuxServer security: [https://docs.linuxserver.io/selkies/user-guide/security/](https://docs.linuxserver.io/selkies/user-guide/security/)

- \[S15\] Selkies upstream: [https://github.com/selkies-project/selkies](https://github.com/selkies-project/selkies)

