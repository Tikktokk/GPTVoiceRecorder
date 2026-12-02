"""Owner authentication: scrypt password hash, server-side sessions, CSRF, rate limits.

* One owner. The password hash (never the password) comes from a secret file.
* Session cookie "__Host-vr": random 256-bit token, HttpOnly, Secure, SameSite=Strict,
  Path=/. Only its SHA-256 is stored.
* Absolute and idle expiry; destructive actions need re-authentication within
  REAUTH minutes.
* CSRF: per-session token required on every state-changing request, plus an
  Origin/Referer check against the configured public origin.
* Login throttling: per-IP and global failure budgets with lockout.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

COOKIE = "__Host-vr"
SCRYPT_N, SCRYPT_R, SCRYPT_P = 2 ** 15, 8, 1


def hash_password(password: str, *, n: int = SCRYPT_N, r: int = SCRYPT_R, p: int = SCRYPT_P) -> str:
    if len(password) < 12:
        raise ValueError("use at least 12 characters")
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(password.encode(), salt=salt, n=n, r=r, p=p, maxmem=128 * 1024 * 1024, dklen=32)
    b64 = lambda b: base64.b64encode(b).decode()  # noqa: E731
    return f"scrypt${n}${r}${p}${b64(salt)}${b64(dk)}"


def verify_password(password: str, encoded: str) -> bool:
    try:
        scheme, n, r, p, salt_b64, dk_b64 = encoded.strip().split("$")
        if scheme != "scrypt":
            return False
        salt, expected = base64.b64decode(salt_b64), base64.b64decode(dk_b64)
        dk = hashlib.scrypt(password.encode(), salt=salt, n=int(n), r=int(r), p=int(p),
                            maxmem=128 * 1024 * 1024, dklen=len(expected))
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(dk, expected)


def _h(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


@dataclass
class AuthSession:
    token_hash: str
    csrf: str
    created: float
    last_seen: float
    last_auth: float

    @property
    def owner_id(self) -> str:
        """Stable, non-secret identifier used for the supervisor lease."""
        return self.token_hash[:32]


@dataclass
class AuthPolicy:
    max_age_s: float = 30 * 86400
    idle_s: float = 7 * 86400
    reauth_s: float = 10 * 60
    ip_failures: int = 5
    ip_window_s: float = 15 * 60
    global_failures: int = 20
    global_window_s: float = 60 * 60


class AuthStore:
    def __init__(self, path: Path, policy: AuthPolicy = AuthPolicy()):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.policy = policy
        self._db = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.executescript("""
            CREATE TABLE IF NOT EXISTS sessions (token_hash TEXT PRIMARY KEY, csrf TEXT NOT NULL,
                created REAL NOT NULL, last_seen REAL NOT NULL, last_auth REAL NOT NULL);
            CREATE TABLE IF NOT EXISTS attempts (at REAL NOT NULL, ip TEXT NOT NULL, ok INTEGER NOT NULL);
            CREATE INDEX IF NOT EXISTS attempts_at ON attempts(at);
        """)
        self._lock = threading.Lock()

    # sessions -----------------------------------------------------------------------
    def create(self) -> tuple[str, AuthSession]:
        token = secrets.token_urlsafe(32)
        now = time.time()
        s = AuthSession(_h(token), secrets.token_urlsafe(24), now, now, now)
        with self._lock:
            self._db.execute("INSERT INTO sessions VALUES (?,?,?,?,?)",
                             (s.token_hash, s.csrf, s.created, s.last_seen, s.last_auth))
        return token, s

    def get(self, token: Optional[str], touch: bool = True) -> Optional[AuthSession]:
        if not token or len(token) > 128:
            return None
        th = _h(token)
        now = time.time()
        with self._lock:
            row = self._db.execute("SELECT token_hash, csrf, created, last_seen, last_auth FROM sessions "
                                   "WHERE token_hash=?", (th,)).fetchone()
            if not row:
                return None
            s = AuthSession(*row)
            if now - s.created > self.policy.max_age_s or now - s.last_seen > self.policy.idle_s:
                self._db.execute("DELETE FROM sessions WHERE token_hash=?", (th,))
                return None
            if touch and now - s.last_seen > 60:
                self._db.execute("UPDATE sessions SET last_seen=? WHERE token_hash=?", (now, th))
                s.last_seen = now
        return s

    def reauthenticated(self, s: AuthSession) -> None:
        with self._lock:
            self._db.execute("UPDATE sessions SET last_auth=? WHERE token_hash=?", (time.time(), s.token_hash))

    def recent_auth(self, s: AuthSession) -> bool:
        return time.time() - s.last_auth <= self.policy.reauth_s

    def delete(self, s: AuthSession) -> None:
        with self._lock:
            self._db.execute("DELETE FROM sessions WHERE token_hash=?", (s.token_hash,))

    def revoke_all(self) -> int:
        with self._lock:
            return self._db.execute("DELETE FROM sessions").rowcount

    # throttling ---------------------------------------------------------------------
    def allowed(self, ip: str) -> bool:
        now = time.time()
        p = self.policy
        with self._lock:
            self._db.execute("DELETE FROM attempts WHERE at < ?", (now - max(p.ip_window_s, p.global_window_s),))
            ip_fail = self._db.execute("SELECT COUNT(*) FROM attempts WHERE ok=0 AND ip=? AND at>?",
                                       (ip, now - p.ip_window_s)).fetchone()[0]
            all_fail = self._db.execute("SELECT COUNT(*) FROM attempts WHERE ok=0 AND at>?",
                                        (now - p.global_window_s,)).fetchone()[0]
        return ip_fail < p.ip_failures and all_fail < p.global_failures

    def record_attempt(self, ip: str, ok: bool) -> None:
        with self._lock:
            self._db.execute("INSERT INTO attempts VALUES (?,?,?)", (time.time(), ip[:64], 1 if ok else 0))
            if ok:
                self._db.execute("DELETE FROM attempts WHERE ip=? AND ok=0", (ip[:64],))


def csrf_ok(session: AuthSession, supplied: Optional[str]) -> bool:
    return bool(supplied) and hmac.compare_digest(session.csrf, supplied)
