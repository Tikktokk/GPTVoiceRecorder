#!/usr/bin/env bash
# Host preparation for the VPS (Ubuntu 24.04). Run as root from the repository root:
#   sudo deploy/host/setup.sh
# Idempotent. Creates the data directories with the ownership the containers expect and
# checks the secret file. It does not touch SSH, the firewall or Docker (see deploy/host/README.md).
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/../.." && pwd)"
[ -f "$ROOT/.env" ] || { echo "create $ROOT/.env from .env.example first" >&2; exit 1; }
# shellcheck disable=SC1091
set -a; . "$ROOT/.env"; set +a

DATA="${VOICEREC_DATA_ROOT:-/srv/voice-recorder}"
UID_="${VOICEREC_UID:-1000}"
GID_="${VOICEREC_GID:-1000}"
GATEWAY_UID=10001

install -d -m 0755 "$DATA"
install -d -m 0700 -o "$UID_" -g "$GID_" "$DATA/profile"      # browser profile: account credentials
install -d -m 0750 -o "$UID_" -g "$GID_" "$DATA/recordings"   # group read for the gateway
install -d -m 0700 -o "$UID_" -g "$GID_" "$DATA/state"
install -d -m 0700 -o "$GATEWAY_UID" -g "$GATEWAY_UID" "$DATA/gateway"

SECRET="$ROOT/secrets/owner_password_hash"
if [ ! -s "$SECRET" ]; then
  echo "missing $SECRET: create it with  make passwd" >&2
  exit 1
fi
grep -q '^scrypt\$' "$SECRET" || { echo "$SECRET is not a scrypt hash" >&2; exit 1; }
chown "$GATEWAY_UID:$GATEWAY_UID" "$SECRET"
chmod 0400 "$SECRET"

if [ "${VOICEREC_TARGET:-test}" = "chatgpt" ] && [ "${VOICEREC_G0_APPROVED:-false}" != "true" ]; then
  echo "WARNING: VOICEREC_TARGET=chatgpt without VOICEREC_G0_APPROVED=true; the supervisor will refuse to run." >&2
fi
echo "ok: $DATA prepared (profile/recordings/state uid $UID_, gateway uid $GATEWAY_UID)"
