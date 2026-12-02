"""Gateway security behaviour (G5/T10 locally): auth, CSRF, throttling, forward-auth, downloads."""

from __future__ import annotations

import json
import time
import pytest

from app.archive.auth import AuthPolicy, hash_password
from app.archive.web import GATEWAY_KEY, GatewaySettings, build_app
from app.common import ipc

ORIGIN = "https://rec.example.test"
PASSWORD = "correct horse battery"
SID = "0b1c2d3e-4f50-4a61-8b72-9c8d7e6f5a4b"


class FakeSupervisor:
    def __init__(self):
        self.calls = []
        self.lease_owner = None

    def handlers(self):
        async def status(a):
            lease = {"client_id": "cxxxxxxxx", "owner": self.lease_owner} if self.lease_owner else None
            return {"state": "ACTIVE" if lease else "IDLE", "lease": lease}

        async def record(op):
            async def h(a):
                self.calls.append((op, a))
                return {"state": "CONNECTING", "lease": {"client_id": a.get("client_id"), "owner": "x"}}
            return h

        return status, record


@pytest.fixture
async def env(tmp_path, aiohttp_client):
    rec = tmp_path / "rec" / "2026-12-01" / SID
    (rec / "chunks").mkdir(parents=True)
    (rec / "manifest.json").write_text(json.dumps({
        "session_id": SID, "status": "complete", "started_utc": "2026-12-01T10:00:00.000Z",
        "final": {"duration_s": 12.5, "bytes": 2000}, "chunks": [{"file": "chunks/000000.mka"}]}))
    (rec / "conversation.flac").write_bytes(b"fLaC" + bytes(range(256)) * 8)
    (rec / "chunks" / "000000.mka").write_bytes(b"chunk")
    (tmp_path / "secret.txt").write_text("outside")

    fake = FakeSupervisor()
    status, record = fake.handlers()
    sock = tmp_path / "sup.sock"
    server = await ipc.serve_unix(sock, {"status": status, "start": await record("start"),
                                         "stop": await record("stop"), "heartbeat": await record("heartbeat"),
                                         "ack": await record("ack"), "delete": await record("delete")})
    gs = GatewaySettings(public_origin=ORIGIN, password_hash=hash_password(PASSWORD, n=2 ** 12),
                         db_path=tmp_path / "auth.db", recordings_dir=tmp_path / "rec", ipc_socket=sock,
                         insecure_dev_cookies=True, policy=AuthPolicy(reauth_s=600))
    client = await aiohttp_client(build_app(gs))
    yield client, fake, gs
    server.close()


async def login(client, password=PASSWORD, origin=ORIGIN):
    r = await client.get("/login")
    token = client.session.cookie_jar.filter_cookies(client.make_url("/")).get("vr_form").value
    return await client.post("/login", data={"form_token": token, "password": password, "next": "/"},
                             headers={"Origin": origin}, allow_redirects=False)


def csrf_of(html: str) -> str:
    return html.split('name="csrf-token" content="')[1].split('"')[0]


async def test_pages_require_login(env):
    client, _, _ = env
    for path in ("/", "/archive", f"/archive/{SID}", f"/archive/{SID}/download/conversation.flac"):
        r = await client.get(path, allow_redirects=False)
        assert r.status == 302 and r.headers["Location"].startswith("/login"), path
    r = await client.get("/api/status")
    assert r.status == 401


async def test_forward_auth_unauthenticated(env):
    client, _, _ = env
    r = await client.get("/auth/verify", headers={"X-Forwarded-Uri": "/desktop/"}, allow_redirects=False)
    assert r.status == 302 and "/login?next=/desktop/" in r.headers["Location"]
    r = await client.get("/auth/verify", headers={"Upgrade": "websocket"}, allow_redirects=False)
    assert r.status == 401


async def test_login_flow_and_headers(env):
    client, _, _ = env
    r = await login(client, "wrong password!!")
    assert r.status == 401
    r = await login(client)
    assert r.status == 302
    r = await client.get("/")
    assert r.status == 200
    for h in ("Content-Security-Policy", "X-Frame-Options", "Referrer-Policy", "X-Content-Type-Options"):
        assert h in r.headers
    assert "script-src 'self'" in r.headers["Content-Security-Policy"]
    # "no-referrer" would make browsers send "Origin: null" on POST and break the origin check
    assert r.headers["Referrer-Policy"] == "same-origin"
    assert r.headers["Cache-Control"] == "no-store"


async def test_login_cross_origin_and_missing_form_token(env):
    client, _, _ = env
    r = await login(client, origin="https://evil.example")
    assert r.status == 403
    r = await client.post("/login", data={"password": PASSWORD}, headers={"Origin": ORIGIN},
                          allow_redirects=False)
    assert r.status == 403


async def test_login_throttled_after_failures(env):
    client, _, _ = env
    for _ in range(5):
        assert (await login(client, "nope nope nope")).status == 401
    r = await login(client)       # even the right password is refused while locked out
    assert r.status == 429


async def test_api_requires_csrf_and_same_origin(env):
    client, fake, _ = env
    await login(client)
    html = await (await client.get("/")).text()
    csrf = csrf_of(html)
    body = {"client_id": "cabcdef0123456789"}
    r = await client.post("/api/start", json=body, headers={"Origin": ORIGIN})
    assert r.status == 403                                  # no CSRF token
    r = await client.post("/api/start", json=body, headers={"X-CSRF-Token": csrf, "Origin": "https://evil"})
    assert r.status == 403                                  # wrong origin
    r = await client.post("/api/start", json=body, headers={"X-CSRF-Token": csrf, "Origin": ORIGIN})
    assert r.status == 200
    data = await r.json()
    assert "owner" not in (data.get("lease") or {})         # lease owner id never sent to the browser
    op, args = fake.calls[-1]
    assert op == "start" and args["client_id"] == body["client_id"] and len(args["owner"]) == 32


async def test_forward_auth_enforces_single_owner_lease(env):
    client, fake, _ = env
    await login(client)
    assert (await client.get("/auth/verify")).status == 200
    fake.lease_owner = "someone-else"
    time.sleep(1.1)  # status cache
    r = await client.get("/auth/verify", allow_redirects=False)
    assert r.status == 403


@pytest.mark.parametrize("name", ["../../secret.txt", "chunks/../manifest.json.bak", "%2e%2e/secret.txt",
                                  "chunks/000000.mka/../../x", "ffmpeg.log", "concat.txt"])
async def test_download_rejects_unlisted_and_traversal(env, name):
    client, _, _ = env
    await login(client)
    r = await client.get(f"/archive/{SID}/download/{name}")
    assert r.status == 404


async def test_download_supports_range(env):
    client, _, _ = env
    await login(client)
    r = await client.get(f"/archive/{SID}/download/conversation.flac", headers={"Range": "bytes=0-3"})
    assert r.status == 206 and await r.read() == b"fLaC"
    assert r.headers["Content-Disposition"].startswith("attachment")
    r = await client.get(f"/archive/{SID}/download/chunks/000000.mka")
    assert r.status == 200
    r = await client.get("/archive/not-a-uuid/download/conversation.flac")
    assert r.status == 404


async def test_delete_needs_confirmation_and_recent_auth(env):
    client, fake, gs = env
    await login(client)
    html = await (await client.get(f"/archive/{SID}")).text()
    csrf = csrf_of(html)
    r = await client.post(f"/archive/{SID}/delete", data={"csrf": csrf}, headers={"Origin": ORIGIN})
    assert r.status == 400 and not fake.calls
    gw = client.server.app[GATEWAY_KEY]
    gw.auth._db.execute("UPDATE sessions SET last_auth = 0")          # stale authentication
    r = await client.post(f"/archive/{SID}/delete", data={"csrf": csrf, "confirm": "yes"},
                          headers={"Origin": ORIGIN}, allow_redirects=False)
    assert r.status == 302 and r.headers["Location"].startswith("/reauth")
    gw.auth._db.execute("UPDATE sessions SET last_auth = ?", (time.time(),))
    r = await client.post(f"/archive/{SID}/delete", data={"csrf": csrf, "confirm": "yes"},
                          headers={"Origin": ORIGIN}, allow_redirects=False)
    assert r.status == 302 and r.headers["Location"] == "/archive?deleted=1"
    assert fake.calls[-1] == ("delete", {"session_id": SID})


async def test_secure_cookie_attributes(tmp_path, aiohttp_client):
    gs = GatewaySettings(public_origin=ORIGIN, password_hash=hash_password(PASSWORD, n=2 ** 12),
                         db_path=tmp_path / "a.db", recordings_dir=tmp_path, ipc_socket=tmp_path / "s.sock")
    client = await aiohttp_client(build_app(gs))
    r = await client.get("/login")
    set_cookie = r.headers["Set-Cookie"]
    assert "HttpOnly" in set_cookie and "SameSite=Strict" in set_cookie and "Secure" in set_cookie
    assert gs.cookie_name == "__Host-vr"


async def test_safe_next_rejects_open_redirect(env):
    from app.archive.web import safe_next
    for bad in ("//evil.com", "https://evil.com", "/\\evil.com", "javascript:alert(1)", None, ""):
        assert safe_next(bad) == "/"
    assert safe_next("/archive?x=1") == "/archive?x=1"
