# Host setup (Hostinger VPS, Ubuntu 24.04)

Spec section 6, steps 1–3. Do these before the first `docker compose up`.

## 1. Base system

- Log in with an SSH key and create a sudo user. In `/etc/ssh/sshd_config.d/50-hardening.conf`:
  `PasswordAuthentication no`, `PermitRootLogin no`, `KbdInteractiveAuthentication no`.
  Then run `systemctl reload ssh`, and test a second session before closing the first.
- `apt update && apt full-upgrade`, enable `unattended-upgrades`.
- Install Docker Engine and the Compose plugin from Docker's apt repository. Do not add
  the Docker socket to any container.
- Check disk space: about 1.4 GB per recorded hour of master + chunks, plus 2× headroom while
  finalising (`VOICEREC_DISK_*` thresholds in `.env`).

## 2. Firewall

Docker-published ports bypass `ufw`'s INPUT chain, so restrict what is published instead.
Only Caddy publishes ports (80/443), and nothing else in `compose.yaml` publishes.

Hostinger panel firewall plus `ufw` on the host:

```
ufw default deny incoming
ufw allow OpenSSH                # or only from your VPN / admin IPs
ufw allow 80/tcp                 # ACME HTTP-01 + redirect (omit for VPN-only with DNS-01)
ufw allow 443/tcp
# WebRTC transport only (compose.webrtc.yaml):
# ufw allow 59000/udp
ufw enable
```

Never publish 3000/3001 (viewer), 47811 (control bridge, loopback only), PulseAudio, or a
browser debugging port.

## 3. Access model

Pick one:

- **Public HTTPS with the gateway's login** (default). Point `VOICEREC_DOMAIN` at the VPS.
  Caddy obtains a certificate. Every page, the viewer and its WebSocket require the owner session.
- **VPN-only (preferred by the spec)**: WireGuard or Tailscale on the VPS and the iPhone. Set
  `VOICEREC_BIND_ADDR` to the VPS's VPN address so Caddy listens only there. You still need a
  certificate the iPhone trusts. Either use a public DNS name that resolves to the VPN
  address and obtain it with the DNS-01 challenge (needs a Caddy build with your DNS
  provider's module), or keep port 80 open publicly for HTTP-01. The gateway login stays on
  in both cases.

## 4. Data directories and secrets

```
cp .env.example .env        # fill in domain, origin, TZ; keep TARGET=test until G0
make passwd                 # writes secrets/owner_password_hash
sudo deploy/host/setup.sh   # creates $VOICEREC_DATA_ROOT/{profile,recordings,state,gateway}
make up
```

`profile/` holds the signed-in browser profile (bearer-equivalent credentials). Exclude it
from unencrypted backups and keep it separate from `recordings/`.

## 5. Log rotation and restart

All services use `restart: unless-stopped` and json-file logs (10 MB × 5). Docker's own daemon
log rotation is not needed beyond that. Logs never contain audio or transcripts.
