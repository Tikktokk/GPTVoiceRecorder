# Runbook

Commands run from the repository root on the VPS. `make help` lists the shortcuts.

## Install (once)

1. Host: [deploy/host/README.md](../deploy/host/README.md) (SSH, firewall, Docker, VPN choice).
2. `cp .env.example .env`, then set `VOICEREC_DOMAIN`, `VOICEREC_PUBLIC_ORIGIN` and `TZ`. Leave
   `VOICEREC_TARGET=test` and `VOICEREC_G0_APPROVED=false` until gate G0 is cleared.
3. `make passwd` (owner password, 12+ characters, stored only as a scrypt hash).
4. `sudo deploy/host/setup.sh`, then `make up`. Check health with `docker compose ps` (all `healthy`).
5. On the iPhone, open `https://<domain>/`, sign in, and Share → Add to Home Screen.

## Phone setup (G1)

- Use Safari with wired or Bluetooth headphones. Speaker playback leaks into the mic, and the
  user channel would then contain the assistant acoustically (not digitally).
- On the first Start, Safari asks for the microphone for `<domain>`: Allow. Safari ▸ Settings for
  this site ▸ Microphone: Allow, so it is not asked again.
- The page holds a screen wake lock while recording. If the screen still locks during a long
  session, set Display & Brightness ▸ Auto-Lock to Never while recording, and use a charger.
- The phone mic is forwarded only while a session is running. The viewer is unloaded afterwards.

## Normal use

- **Start**: tap Start. You hear a "ready" tone when the recorder is armed. In manual control
  mode, tap the Voice button in the viewer. In extension mode, Voice starts by itself.
- **Stop**: say the stop phrase (tone/"hey jarvis", depending on `VOICEREC_DETECTOR`), or tap Stop.
  Voice is ended, the recorder closes, and the master is verified. The "saved" tone confirms it.
- **Archive**: Archive ▸ session ▸ FLAC (master, L = you, R = assistant) or Opus (listening copy).

## Emergency stop

Any of these stops the recording and keeps and finalises the audio:

- the Stop button (works from any signed-in device, even when another device holds the session);
- `make stop` on the VPS;
- `docker compose stop browser`, which finalises the session within the 300 s stop grace.

Do **not** `docker kill` unless the above fail. Recovery still salvages closed segments on
the next start (`supervisor_restart`, partial).

## Status and monitoring

- `make status`: state, lease and heartbeat age, recorder health, last result, disk, controller.
- `make devices`: current audio routing (must show `problems: []`).
- `docker compose logs -f browser gateway`: lifecycle events only, never audio or transcripts.
- Watch: free disk (`status.storage`), lease age, recorder stalls, `viewer_capture_wrong_source`
  warnings, and backup age.

## Disconnected phone

When heartbeats or the viewer stop for 15 s (`VOICEREC_DISCONNECT_GRACE_SECONDS`), the session
stops as `client_disconnected` / `viewer_disconnected` and is saved as **partial**. The audio up
to the stop is kept. Reopen the bookmark and Start again: a new session begins (no resume).

## Provider login or usage limit (after G0)

The session stops as `provider_blocked`, with no retry or account switch. Open the bookmark,
start a session so the viewer loads, and resolve the message by hand in the remote browser.
Then Stop and Start again.

**Manual login (after G0).** Set `VOICEREC_TARGET=chatgpt`, `VOICEREC_G0_APPROVED=true`,
`VOICEREC_CONTROL_MODE=manual`, then `make up`. Open the viewer, sign in to chatgpt.com, and
complete MFA yourself. Allow the microphone for chatgpt.com in the remote Chromium. The password
is not saved: password saving is disabled by policy. The session cookie lives in `profile/`.

## Disk full

- Below 20 GB free: warning on the status page. Below 5 GB (or below the projected 2 h need),
  Start is refused. Below 2 GB, the active session stops (`disk_low`) and is finalised.
- Recovery: back up and delete old sessions (archive ▸ delete), or remove `chunks/` from
  sessions whose master is verified and backed up:
  `rm -r $VOICEREC_DATA_ROOT/recordings/<date>/<id>/chunks`. The master and manifest stay.
- If finalisation itself lacked space, the manifest says
  `insufficient_space_for_finalisation`. The chunks are intact: free space, then re-run
  finalisation (next section).

## Corrupt or missing chunk

Finalisation never hides it. Damaged segments are salvaged, and missing time becomes silence
listed under `gaps` (`missing_chunk`). The session is `partial`, and the detail page lists the
problems. To re-run finalisation for a stored session, for example after freeing space or
restoring chunks from backup (check `make status` shows no active session first):

```
docker compose exec -T browser s6-setuidgid abc sh -c \
  'cd /opt/voicerec && python3 -m app.recorder.refinalise <date>/<session-id>'
```

This updates the manifest and archive index, keeps the earlier errors under `refinalised`,
and never upgrades a session to `complete`.

## Audio isolation check (after any routing, image or Selkies change)

1. `make test` (the integration tests check isolation with independent tones) and
   `make dev-stack-test` on a dev machine.
2. On the VPS, `make devices` must show the browser capture on `voicerec_mic`, the viewer
   capture on `output.monitor`, and no problems.
3. Record 30 s with headphones: speak, then let the assistant talk. In the FLAC, the left
   channel must not contain the assistant except as faint acoustic leakage. If it does, stop
   using the system (`cross_feed_detected` should already have stopped it).

## Verify the ChatGPT UI profile (after G0, before extension mode)

1. In manual mode, start Voice by hand and note the accessible names of the start and end
   Voice buttons (remote Chromium ▸ right-click ▸ Inspect ▸ Accessibility pane).
2. Put exact, anchored regexes in `app/control/profiles/chatgpt.json` and check the login and
   limit selectors and texts. Set `"verified": true`, rebuild, and set `VOICEREC_CONTROL_MODE=extension`.
3. Start 10 sessions: the start must be verified each time, and an ambiguous or missing button
   must fail closed (G3). Re-verify after every ChatGPT UI change. Unexpected states stop safely.

## Browser / image update and rollback

1. Look up the new digest:
   `docker buildx imagetools inspect lscr.io/linuxserver/chromium:latest`.
2. On a staging copy (or the dev stack), change `CHROMIUM_IMAGE` in `deploy/browser/Dockerfile`,
   then `make test`, `make dev-up`, `make dev-stack-test`, and check Selkies' variables still
   exist (see `upstream.lock` notes).
3. Update `upstream.lock` (digest, versions), deploy with `make up`, and run one short real session.
4. Rollback: restore the previous digest from `upstream.lock` (or git) and `make up`. The
   profile and recordings volumes are unaffected.

## Backup and restore

- **Recordings** (`$VOICEREC_DATA_ROOT/recordings`): back up each session directory. Its
  `manifest.json` holds SHA-256 sums of the master and listening copy. Encrypt off-site
  copies; recordings are private data, including third-party speech.
- **Profile** (`profile/`): bearer-equivalent credentials. Back it up only encrypted, or not at
  all (re-login is the alternative).
- **Gateway** (`gateway/auth.sqlite3`): only login sessions; it can be lost safely.
- **State** (`state/voicerec.sqlite3`): session index and events, rebuilt from manifests if lost.
- Restore: stop the stack, copy the directories back, run
  `chown -R $VOICEREC_UID:$VOICEREC_GID recordings state profile`, then `sudo deploy/host/setup.sh`
  and `make up`. Verify the masters with `sha256sum` against `manifest.json`.

## Deletion

Archive ▸ session ▸ "Permanently delete" requires the confirmation box and a sign-in within
the last 10 minutes. It removes the whole session directory (master, chunks, manifest) and
cannot be undone. Off-site backups must be deleted separately. Device lost: sign out every device by deleting `$VOICEREC_DATA_ROOT/gateway/auth.sqlite3`
and running `docker compose restart gateway`, then set a new password with `make passwd` and
restart the gateway again. Changing the password alone does not end existing sessions.
