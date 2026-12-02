# Local development stack

Runs the real three services (browser + supervisor, gateway, Caddy) on
`http://localhost:8765`, with no TLS and bound to loopback only. Uses `deploy/dev/dev.env`
(synthetic target, extension control, tone stop detector) and keeps data in `./data/dev/`.

```
mkdir -p data/dev/{profile,recordings,state,gateway} && chmod 0777 data/dev/gateway
make passwd                     # once; writes secrets/owner_password_hash
make dev-up                     # build + start
make dev-stack-test             # full session inside the container (no phone needed)
make dev-down
```

`make dev-stack-test` runs `tests/stack/stack_session.py` inside the browser container. It
stands in for the phone only: a `pcmflux` playback stream into the mic sink and a `pcmflux`
capture of the assistant monitor. The extension starts Voice on the synthetic page in the real
Chromium, which captures the microphone and plays the echo. The recorder records, the stop
detector hears the stop tone, and the session is finalised.

A desktop browser with no microphone permission shows the expected refusal
"the viewer is not forwarding the phone microphone". The supervisor will not arm without both
viewer audio directions.

Never use the dev override on a server: it disables Secure cookies and TLS.
