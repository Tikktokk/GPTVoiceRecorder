"""aiohttp gateway: the only HTTP service the reverse proxy exposes.

Routes
  GET  /login /reauth, POST /login /reauth /logout
  GET  /                         entry page (status bar + embedded viewer)
  GET  /api/status               supervisor status (lease owner id stripped)
  POST /api/start|stop|heartbeat|ack      [CSRF]
  GET  /archive, /archive/{id}, /archive/{id}/download/{file...}   (Range supported)
  POST /archive/{id}/delete      [CSRF + recent re-authentication]
  GET  /auth/verify              Caddy forward_auth for the viewer (incl. WebSocket upgrades)
  GET  /healthz
"""

from __future__ import annotations

import asyncio
import hmac
import logging
import os
import secrets
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, Optional
from urllib.parse import quote, urlsplit

from aiohttp import web

from app.archive import templates as T
from app.archive.auth import COOKIE, AuthPolicy, AuthSession, AuthStore, csrf_ok, verify_password
from app.archive.catalog import Catalog
from app.common import ipc
from app.common.fsutil import is_session_id

log = logging.getLogger("voicerec.gateway")
STATIC = Path(__file__).parent / "static"
FORM_COOKIE = "vr_form"


@dataclass
class GatewaySettings:
    public_origin: str
    password_hash: str
    db_path: Path
    recordings_dir: Path
    ipc_socket: Path
    viewer_path: str = "/desktop/"
    insecure_dev_cookies: bool = False
    g0_approved: bool = False
    target: str = "test"
    policy: AuthPolicy = field(default_factory=AuthPolicy)

    @property
    def cookie_name(self) -> str:
        return "vr_dev" if self.insecure_dev_cookies else COOKIE

    @classmethod
    def from_env(cls) -> "GatewaySettings":
        e = os.environ.get
        hash_file = Path(e("VOICEREC_OWNER_PASSWORD_HASH_FILE", "/run/secrets/owner_password_hash"))
        pw = e("VOICEREC_OWNER_PASSWORD_HASH") or (hash_file.read_text().strip() if hash_file.exists() else "")
        if not pw.startswith("scrypt$"):
            raise SystemExit("owner password hash missing: run `python -m app.archive.passwd` "
                             "and store the output in the secret file")
        origin = e("VOICEREC_PUBLIC_ORIGIN", "")
        if not origin.startswith("https://") and e("VOICEREC_DEV_INSECURE_COOKIES") != "true":
            raise SystemExit("VOICEREC_PUBLIC_ORIGIN must be an https:// origin")
        return cls(
            public_origin=origin.rstrip("/"), password_hash=pw,
            db_path=Path(e("VOICEREC_GATEWAY_DB", "/srv/voice-recorder/gateway/auth.sqlite3")),
            recordings_dir=Path(e("VOICEREC_RECORDINGS_DIR", "/srv/voice-recorder/recordings")),
            ipc_socket=Path(e("VOICEREC_IPC_SOCKET", "/run/voicerec-ipc/supervisor.sock")),
            viewer_path=e("VOICEREC_VIEWER_PATH", "/desktop/"),
            insecure_dev_cookies=e("VOICEREC_DEV_INSECURE_COOKIES") == "true",
            g0_approved=e("VOICEREC_G0_APPROVED", "false") == "true",
            target=e("VOICEREC_TARGET", "test"),
            policy=AuthPolicy(
                max_age_s=float(e("VOICEREC_SESSION_MAX_AGE_DAYS", "30")) * 86400,
                idle_s=float(e("VOICEREC_SESSION_IDLE_DAYS", "7")) * 86400,
                reauth_s=float(e("VOICEREC_REAUTH_MINUTES", "10")) * 60),
        )


def safe_next(value: Optional[str]) -> str:
    if not value or not value.startswith("/") or value.startswith("//") or "\\" in value:
        return "/"
    parts = urlsplit(value)
    if parts.scheme or parts.netloc:
        return "/"
    return value


CSP = ("default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
       "media-src 'self' blob:; connect-src 'self'; frame-src 'self'; frame-ancestors 'none'; "
       "base-uri 'none'; form-action 'self'; object-src 'none'")


@web.middleware
async def security_headers(request: web.Request, handler):
    try:
        resp = await handler(request)
    except web.HTTPException as exc:
        resp = exc
    if request.path.startswith("/auth/verify"):
        return resp
    resp.headers.setdefault("Content-Security-Policy", CSP)
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    # Not "no-referrer": with it browsers send "Origin: null" on same-origin POSTs.
    resp.headers.setdefault("Referrer-Policy", "same-origin")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("Permissions-Policy", "microphone=(self), camera=(), geolocation=(), "
                                                  "screen-wake-lock=(self)")
    if not request.path.startswith("/static/"):
        resp.headers.setdefault("Cache-Control", "no-store")
    if isinstance(resp, web.HTTPException):
        raise resp
    return resp


class Gateway:
    def __init__(self, gs: GatewaySettings):
        self.gs = gs
        self.auth = AuthStore(gs.db_path, gs.policy)
        self.catalog = Catalog(gs.recordings_dir)
        self._status_cache: tuple[float, Optional[Dict[str, Any]]] = (0.0, None)
        self._storage_cache: tuple[float, Optional[Dict[str, Any]]] = (0.0, None)

    # -- helpers -------------------------------------------------------------------
    def client_ip(self, request: web.Request) -> str:
        # The gateway is reachable only from the reverse proxy, which sets X-Forwarded-For.
        xff = request.headers.get("X-Forwarded-For", "")
        return (xff.split(",")[0].strip() if xff else request.remote or "unknown")[:64]

    def session(self, request: web.Request) -> Optional[AuthSession]:
        return self.auth.get(request.cookies.get(self.gs.cookie_name))

    def require(self, request: web.Request) -> AuthSession:
        s = self.session(request)
        if not s:
            raise web.HTTPFound(f"/login?next={quote(safe_next(request.path_qs), safe='/')}")
        return s

    def same_origin(self, request: web.Request) -> bool:
        origin = request.headers.get("Origin")
        if origin:
            return origin == self.gs.public_origin
        ref = request.headers.get("Referer")
        if ref:
            p = urlsplit(ref)
            return f"{p.scheme}://{p.netloc}" == self.gs.public_origin
        return False

    async def require_post(self, request: web.Request, form: Optional[Dict[str, str]] = None) -> AuthSession:
        s = self.session(request)
        if not s:
            raise web.HTTPUnauthorized(text="sign in required")
        if not self.same_origin(request):
            raise web.HTTPForbidden(text="cross-origin request refused")
        supplied = request.headers.get("X-CSRF-Token") or (form or {}).get("csrf")
        if not csrf_ok(s, supplied):
            raise web.HTTPForbidden(text="invalid CSRF token")
        return s

    def set_cookie(self, resp: web.StreamResponse, name: str, value: str, max_age: Optional[int]) -> None:
        resp.set_cookie(name, value, max_age=max_age, path="/", httponly=True,
                        secure=not self.gs.insecure_dev_cookies, samesite="Strict")

    async def cached_status(self) -> Optional[Dict[str, Any]]:
        at, val = self._status_cache
        if time.monotonic() - at < 1.0:
            return val
        try:
            val = await ipc.call(self.gs.ipc_socket, "status", {}, timeout=3)
        except ipc.IPCError:
            val = None
        self._status_cache = (time.monotonic(), val)
        return val

    async def storage(self) -> Dict[str, Any]:
        at, val = self._storage_cache
        if val is None or time.monotonic() - at > 30:
            val = await asyncio.to_thread(self.catalog.storage)
            self._storage_cache = (time.monotonic(), val)
        return val

    @staticmethod
    def html(body: str, status: int = 200) -> web.Response:
        return web.Response(text=body, status=status, content_type="text/html")

    # -- login ---------------------------------------------------------------------
    async def login_get(self, request: web.Request) -> web.Response:
        reauth = request.path == "/reauth"
        if reauth and not self.session(request):
            raise web.HTTPFound("/login")
        token = secrets.token_urlsafe(24)
        resp = self.html(T.login_page(token, safe_next(request.query.get("next")), None, reauth))
        self.set_cookie(resp, FORM_COOKIE, token, 600)
        return resp

    async def login_post(self, request: web.Request) -> web.Response:
        reauth = request.path == "/reauth"
        ip = self.client_ip(request)
        form = await request.post()
        next_url = safe_next(form.get("next"))
        token = secrets.token_urlsafe(24)

        def fail(msg: str, status: int = 401) -> web.Response:
            resp = self.html(T.login_page(token, next_url, msg, reauth), status)
            self.set_cookie(resp, FORM_COOKIE, token, 600)
            return resp

        if not self.same_origin(request):
            return fail("Request refused.", 403)
        if not csrf_ok_form(request.cookies.get(FORM_COOKIE), form.get("form_token")):
            return fail("The form expired. Please try again.", 403)
        if not self.auth.allowed(ip):
            return fail("Too many attempts. Wait 15 minutes and try again.", 429)
        password = str(form.get("password", ""))[:256]
        ok = await asyncio.to_thread(verify_password, password, self.gs.password_hash)
        self.auth.record_attempt(ip, ok)
        if not ok:
            log.warning("failed login from %s", ip)
            return fail("Incorrect password.")
        resp = web.HTTPFound(next_url)
        if reauth:
            s = self.session(request)
            if not s:
                raise web.HTTPFound("/login")
            self.auth.reauthenticated(s)
        else:
            old = self.session(request)
            if old:
                self.auth.delete(old)   # no session fixation: always a fresh token
            tok, _ = self.auth.create()
            self.set_cookie(resp, self.gs.cookie_name, tok, int(self.gs.policy.max_age_s))
        resp.del_cookie(FORM_COOKIE, path="/")
        raise resp

    async def logout(self, request: web.Request) -> web.Response:
        form = await request.post()
        s = await self.require_post(request, dict(form))
        self.auth.delete(s)
        resp = web.HTTPFound("/login")
        resp.del_cookie(self.gs.cookie_name, path="/")
        raise resp

    # -- pages ---------------------------------------------------------------------
    async def index(self, request: web.Request) -> web.Response:
        s = self.require(request)
        banner = None
        if not self.gs.g0_approved:
            banner = ("Provider permission (G0) not confirmed: use only the synthetic test endpoint, "
                      "not ChatGPT.")
        return self.html(T.entry_page(s.csrf, self.gs.viewer_path, banner))

    async def archive(self, request: web.Request) -> web.Response:
        s = self.require(request)
        items = await asyncio.to_thread(self.catalog.list)
        notice = "Recording deleted." if request.query.get("deleted") == "1" else None
        return self.html(T.archive_page(s.csrf, items, await self.storage(), notice))

    async def detail(self, request: web.Request) -> web.Response:
        s = self.require(request)
        sid = request.match_info["sid"]
        d = await asyncio.to_thread(self.catalog.detail, sid) if is_session_id(sid) else None
        if not d:
            raise web.HTTPNotFound(text="not found")
        return self.html(T.detail_page(s.csrf, d))

    async def download(self, request: web.Request) -> web.StreamResponse:
        self.require(request)
        sid, name = request.match_info["sid"], request.match_info["name"]
        found = self.catalog.file(sid, name) if is_session_id(sid) else None
        if not found:
            raise web.HTTPNotFound(text="not found")
        path, ctype = found
        fname = f"{sid[:8]}-{path.name}"
        resp = web.FileResponse(path, headers={
            "Content-Type": ctype, "Content-Disposition": f'attachment; filename="{fname}"',
            "Cache-Control": "private, no-store"})
        return resp

    async def delete(self, request: web.Request) -> web.Response:
        form = dict(await request.post())
        s = await self.require_post(request, form)
        sid = request.match_info["sid"]
        if not is_session_id(sid):
            raise web.HTTPNotFound(text="not found")
        if form.get("confirm") != "yes":
            return self.html(T.message_page("Not deleted", "Tick the confirmation box to delete.", s.csrf), 400)
        if not self.auth.recent_auth(s):
            raise web.HTTPFound(f"/reauth?next=/archive/{sid}")
        try:
            await ipc.call(self.gs.ipc_socket, "delete", {"session_id": sid}, timeout=60)
        except ipc.IPCError as exc:
            return self.html(T.message_page("Not deleted", exc.message, s.csrf), 409)
        raise web.HTTPFound("/archive?deleted=1")

    # -- API -----------------------------------------------------------------------
    async def api_status(self, request: web.Request) -> web.Response:
        s = self.session(request)
        if not s:
            raise web.HTTPUnauthorized(text="sign in required")
        try:
            st = await ipc.call(self.gs.ipc_socket, "status", {}, timeout=5)
        except ipc.IPCError as exc:
            return web.json_response({"state": "UNAVAILABLE", "message": exc.message}, status=503)
        lease = st.get("lease")
        if lease:
            lease["mine_owner"] = lease.pop("owner", None) == s.owner_id
        st["storage"] = await self.storage()
        return web.json_response(st)

    async def _api_post(self, request: web.Request, op: str, args: Dict[str, Any]) -> web.Response:
        try:
            result = await ipc.call(self.gs.ipc_socket, op, args, timeout=15)
        except ipc.IPCError as exc:
            status = {"busy": 409, "unavailable": 503, "recovering": 503, "disk": 507,
                      "bad_request": 400}.get(exc.code, 500)
            return web.json_response({"error": exc.code, "message": exc.message}, status=status)
        if isinstance(result, dict) and isinstance(result.get("lease"), dict):
            result["lease"].pop("owner", None)
        return web.json_response(result)

    async def _json_body(self, request: web.Request) -> Dict[str, Any]:
        if request.content_length and request.content_length > 4096:
            raise web.HTTPRequestEntityTooLarge(max_size=4096, actual_size=request.content_length)
        try:
            body = await request.json() if request.can_read_body else {}
        except ValueError:
            raise web.HTTPBadRequest(text="invalid JSON")
        return body if isinstance(body, dict) else {}

    async def api_start(self, request: web.Request) -> web.Response:
        s = await self.require_post(request)
        body = await self._json_body(request)
        return await self._api_post(request, "start", {"client_id": str(body.get("client_id", ""))[:64],
                                                       "owner": s.owner_id})

    async def api_stop(self, request: web.Request) -> web.Response:
        await self.require_post(request)
        return await self._api_post(request, "stop", {"reason": "manual_stop"})

    async def api_heartbeat(self, request: web.Request) -> web.Response:
        await self.require_post(request)
        body = await self._json_body(request)
        return await self._api_post(request, "heartbeat", {"client_id": str(body.get("client_id", ""))[:64]})

    async def api_ack(self, request: web.Request) -> web.Response:
        await self.require_post(request)
        return await self._api_post(request, "ack", {})

    # -- forward auth for the viewer ----------------------------------------------------
    async def verify(self, request: web.Request) -> web.Response:
        s = self.session(request)
        upgrade = request.headers.get("Upgrade", "").lower() == "websocket"
        if not s:
            if upgrade or request.headers.get("X-Forwarded-Method", "GET") != "GET":
                return web.Response(status=401, text="sign in required")
            uri = request.headers.get("X-Forwarded-Uri", self.gs.viewer_path)
            raise web.HTTPFound(f"/login?next={quote(safe_next(uri), safe='/')}")
        st = await self.cached_status()
        lease = (st or {}).get("lease")
        if lease and lease.get("owner") and lease["owner"] != s.owner_id:
            return web.Response(status=403, text="another device holds the active session")
        return web.Response(status=200, text="ok")

    async def healthz(self, request: web.Request) -> web.Response:
        return web.Response(text="ok")


def csrf_ok_form(cookie: Optional[str], field: Optional[str]) -> bool:
    return bool(cookie) and bool(field) and hmac.compare_digest(str(cookie), str(field))


GATEWAY_KEY: "web.AppKey[Gateway]" = web.AppKey("gateway", Gateway)


def build_app(gs: GatewaySettings) -> web.Application:
    gw = Gateway(gs)
    app = web.Application(middlewares=[security_headers], client_max_size=64 * 1024)
    app[GATEWAY_KEY] = gw
    r = app.router
    r.add_get("/login", gw.login_get)
    r.add_post("/login", gw.login_post)
    r.add_get("/reauth", gw.login_get)
    r.add_post("/reauth", gw.login_post)
    r.add_post("/logout", gw.logout)
    r.add_get("/", gw.index)
    r.add_get("/archive", gw.archive)
    r.add_get(r"/archive/{sid}", gw.detail)
    r.add_get(r"/archive/{sid}/download/{name:.+}", gw.download)
    r.add_post(r"/archive/{sid}/delete", gw.delete)
    r.add_get("/api/status", gw.api_status)
    r.add_post("/api/start", gw.api_start)
    r.add_post("/api/stop", gw.api_stop)
    r.add_post("/api/heartbeat", gw.api_heartbeat)
    r.add_post("/api/ack", gw.api_ack)
    r.add_get("/auth/verify", gw.verify)
    r.add_get("/healthz", gw.healthz)
    r.add_static("/static/", STATIC, show_index=False, follow_symlinks=False)
    return app
