from __future__ import annotations

import hashlib
import json
import logging
import ipaddress
import re
import subprocess
import secrets
import threading
import time

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from api.control_auth import FLEET_EDGE_KEY
from common.atomic import write_json_atomic
from common.local_key import HEADER as LOCAL_KEY_HEADER, local_key
from config.settings import settings

logger = logging.getLogger("auth")

COOKIE = "ceravis_session"
_SAVE_EVERY_SECS = 60.0
PROMPT_SECS = 15
REPORT_SECS = 30


def _idle_secs() -> float:
    return max(0.0, float(settings.ui_session_idle_minutes) * 60.0)


def _max_age_secs() -> int:
    return max(60, int(float(settings.ui_session_max_hours) * 3600))


REPLACED = "Signed out: this console was signed in on another browser."
_REPLACED_KEEP_SECS = 3600.0

_PUBLIC = [
    ("GET", r"/api/v1/session"), ("POST", r"/api/v1/session/activity"),
    ("DELETE", r"/api/v1/session"),
    ("POST", r"/api/v1/account/(request-otp|verify)"),
    ("GET", r"/api/v1/account"),
    ("GET", r"/api/v1/setup/state"),
    ("POST", r"/api/v1/media/token"),
    ("POST", r"/api/v1/media/whep/.+"),
]
_CLOUD = [
    ("POST", r"/api/v1/cameras/(ptz|control)"),
    ("GET", r"/api/v1/recordings/(status|timeline)"),
    ("GET", r"/api/v1/recordings/[^/]+/(timeline|playback\.m3u8|snapshot)"),
    ("GET", r"/api/v1/recordings/[^/]+/session/[^/]+/(playback\.m3u8|segment/[^/]+)"),
    ("GET", r"/api/v1/talkback"),
    ("*", r"/api/v1/talkback/(cameras|log|health|credential|check)"),
    ("*", r"/api/v1/talkback/[^/]+/(credential|test|stream)"),
]
_LOCAL_READ = [("GET", r"/api/v1/system/(status|health)")]
_PUBLIC_RE = [(m, re.compile(p + r"/?")) for m, p in _PUBLIC]
_LOCAL_READ_RE = [(m, re.compile(p + r"/?")) for m, p in _LOCAL_READ]
_CLOUD_RE = [(m, re.compile(p + r"/?")) for m, p in _CLOUD]
_MEDIA_HOOK_RE = [("POST", re.compile(r"/api/v1/media/auth/?"))]
_LOOPBACK = {"127.0.0.1", "::1", "localhost"}
_PUBLIC_PAGES = {"/ui/login.html", "/ui/welcome.html"}
_NEXT_RE = re.compile(r"(?:[a-z0-9-]+/)?[a-z0-9-]+\.html")
_ASSET_RE = re.compile(r".+\.(js|css|png|svg|ico|jpg|jpeg|webp|woff2?)", re.IGNORECASE)
_SUBNETS_TTL_SECS = 60.0
_subnets: tuple[float, list] = (0.0, [])


def _matches(rules, method: str, path: str) -> bool:
    return any((m == "*" or m == method) and rx.fullmatch(path) for m, rx in rules)


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class SessionStore:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sessions: dict[str, dict] = {}
        self._replaced: dict[str, float] = {}
        self._loaded = False
        self._dirty_since = 0.0

    @property
    def _file(self):
        return settings.data_path / "ui_sessions.json"

    def _load(self) -> None:
        if self._loaded:
            return
        self._loaded = True
        try:
            if self._file.exists():
                self._sessions = dict(json.loads(self._file.read_text()))
        except Exception:
            logger.warning("unreadable %s — every browser signs in again", self._file,
                           exc_info=True)
            self._sessions = {}

    def _save(self) -> None:
        try:
            write_json_atomic(self._file, self._sessions, mode=0o600, indent=None)
            self._dirty_since = 0.0
        except Exception:
            logger.warning("could not save sessions", exc_info=True)

    def _expired(self, s: dict, now: float) -> bool:
        idle = _idle_secs()
        return (now - s["created"] > _max_age_secs()
                or (idle > 0 and now - s["active"] > idle + PROMPT_SECS + REPORT_SECS))

    def issue(self, email: str = "") -> str:
        token = secrets.token_urlsafe(32)
        now = time.time()
        with self._lock:
            self._load()
            self._replaced = {k: t for k, t in self._replaced.items()
                              if now - t < _REPLACED_KEEP_SECS}
            for k, v in self._sessions.items():
                if not self._expired(v, now):
                    self._replaced[k] = now
            ended = len(self._sessions)
            self._sessions = {_digest(token): {"created": now, "active": now,
                                               "email": email}}
            self._save()
        if ended:
            logger.info("a new sign-in ended %d other session(s)", ended)
        return token

    def replaced(self, token: str | None) -> bool:
        if not token:
            return False
        with self._lock:
            t = self._replaced.get(_digest(token))
        return t is not None and time.time() - t < _REPLACED_KEEP_SECS

    def check(self, token: str | None) -> dict | None:
        if not token:
            return None
        now = time.time()
        with self._lock:
            self._load()
            s = self._sessions.get(_digest(token))
            if s is None:
                return None
            if self._expired(s, now):
                self._sessions.pop(_digest(token), None)
                self._save()
                return None
            return dict(s)

    def touch(self, token: str | None) -> dict | None:
        if not token:
            return None
        now = time.time()
        with self._lock:
            self._load()
            s = self._sessions.get(_digest(token))
            if s is None or self._expired(s, now):
                return None
            s["active"] = now
            self._dirty_since = self._dirty_since or now
            if now - self._dirty_since >= _SAVE_EVERY_SECS:
                self._save()
            return dict(s)

    def revoke(self, token: str | None) -> None:
        if not token:
            return
        with self._lock:
            self._load()
            if self._sessions.pop(_digest(token), None) is not None:
                self._save()

    def revoke_all(self) -> int:
        with self._lock:
            self._load()
            ended = len(self._sessions)
            self._sessions = {}
            if ended:
                self._save()
            return ended


sessions = SessionStore()


def remaining_secs(s: dict) -> int | None:
    idle = _idle_secs()
    if idle <= 0:
        return None
    return max(0, int(s["active"] + idle - time.time()))


def _cookie(scope: dict) -> str | None:
    for name, value in scope.get("headers") or []:
        if name == b"cookie":
            for part in value.decode("latin-1").split(";"):
                k, _, v = part.strip().partition("=")
                if k == COOKIE and v:
                    return v
    return None


def _header(scope: dict, key: bytes) -> bytes | None:
    for name, value in scope.get("headers") or []:
        if name == key:
            return value
    return None


def _loopback(scope: dict) -> bool:
    client = (scope.get("client") or ("", 0))[0]
    return (client in _LOOPBACK and FLEET_EDGE_KEY not in scope
            and _header(scope, b"x-forwarded-for") is None)


def _device_subnets() -> list:
    global _subnets
    now = time.monotonic()
    if now - _subnets[0] < _SUBNETS_TTL_SECS:
        return _subnets[1]
    nets = []
    try:
        out = subprocess.run(["ip", "-4", "-o", "addr", "show"], capture_output=True,
                             text=True, timeout=3).stdout
        for line in out.splitlines():
            parts = line.split()
            if "inet" in parts:
                net = ipaddress.ip_network(parts[parts.index("inet") + 1], strict=False)
                if not net.is_loopback:
                    nets.append(net)
    except (OSError, ValueError, subprocess.SubprocessError):
        nets = []
    _subnets = (now, nets)
    return nets


def on_device_network(scope: dict) -> bool:
    if FLEET_EDGE_KEY in scope or _header(scope, b"x-forwarded-for") is not None:
        return False
    try:
        ip = ipaddress.ip_address((scope.get("client") or ("", 0))[0])
    except ValueError:
        return False
    return not ip.is_loopback and any(ip in net for net in _device_subnets())


def is_local(scope: dict) -> bool:
    return _loopback(scope) and local_key.matches(
        _header(scope, LOCAL_KEY_HEADER.lower().encode("latin-1")))


def session_of(request: Request) -> dict | None:
    return sessions.check(_cookie(request.scope))


def signed_in(request: Request) -> bool:
    return is_local(request.scope) or session_of(request) is not None


def _cookie_header(scope: dict, token: str, max_age: int) -> bytes:
    fleet = FLEET_EDGE_KEY in scope
    path = "/"
    if fleet:
        from config.account_config import effective_edge_id
        path = f"/{effective_edge_id() or scope[FLEET_EDGE_KEY]}/"
    secure = fleet or scope.get("scheme") in ("https", "wss")
    parts = [f"{COOKIE}={token}", f"Path={path}", f"Max-Age={max_age}",
             "HttpOnly", "SameSite=Strict"] + (["Secure"] if secure else [])
    return "; ".join(parts).encode("latin-1")


def _page(path: str) -> bool:
    return (path == "/ui" or path.startswith("/ui/")) and not _ASSET_RE.fullmatch(path)


def _no_store(send):
    async def wrapped(message):
        if message["type"] == "http.response.start":
            headers = [(k, v) for k, v in message.get("headers") or []
                       if k.lower() != b"cache-control"]
            message = {**message, "headers": headers + [(b"cache-control", b"no-store")]}
        await send(message)
    return wrapped


class SessionGate:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] not in ("http", "websocket"):
            return await self.app(scope, receive, send)
        path = scope.get("path", "")
        if _page(path):
            return await self._page(scope, receive, send, path)
        if not path.startswith("/api/"):
            return await self.app(scope, receive, send)
        method = scope.get("method", "GET") if scope["type"] == "http" else "GET"
        allowed = (method == "OPTIONS"
                   or is_local(scope)
                   or (_loopback(scope) and _matches(_LOCAL_READ_RE, method, path))
                   or (_loopback(scope) and _matches(_MEDIA_HOOK_RE, method, path))
                   or _matches(_PUBLIC_RE, method, path)
                   or _matches(_CLOUD_RE, method, path)
                   or sessions.check(_cookie(scope)) is not None)
        if not allowed:
            if scope["type"] == "websocket":
                await send({"type": "websocket.close", "code": 4401})
                return
            answer = {"detail": "Sign in required", "signin": True}
            if sessions.replaced(_cookie(scope)):
                answer["reason"] = REPLACED
            body = json.dumps(answer).encode()
            await send({"type": "http.response.start", "status": 401,
                        "headers": [(b"content-type", b"application/json"),
                                    (b"content-length", str(len(body)).encode())]})
            await send({"type": "http.response.body", "body": body})
            return
        if method == "POST" and path.rstrip("/") == "/api/v1/account/verify":
            return await self._verify(scope, receive, send)
        return await self.app(scope, receive, send)

    async def _page(self, scope, receive, send, path):
        if (path.casefold() in _PUBLIC_PAGES or is_local(scope)
                or sessions.check(_cookie(scope)) is not None):
            return await self.app(scope, receive, _no_store(send))
        if scope["type"] != "http":
            return
        eid = scope.get(FLEET_EDGE_KEY)
        dest = f"/{eid}/ui/login.html" if eid else "/ui/login.html"
        page = path[len("/ui/"):]
        if _NEXT_RE.fullmatch(page):
            dest += "?next=" + page
        await send({"type": "http.response.start", "status": 302,
                    "headers": [(b"location", dest.encode("latin-1")),
                                (b"cache-control", b"no-store"),
                                (b"content-length", b"0")]})
        await send({"type": "http.response.body", "body": b""})

    async def _verify(self, scope, receive, send):
        start: dict | None = None
        chunks: list[bytes] = []

        async def capture(message):
            nonlocal start
            if message["type"] == "http.response.start":
                start = message
                return
            if message["type"] == "http.response.body":
                chunks.append(message.get("body", b""))
                if message.get("more_body"):
                    return
                body = b"".join(chunks)
                headers = list(start.get("headers") or [])
                if start["status"] == 200:
                    try:
                        answer = json.loads(body)
                    except ValueError:
                        answer = {}
                    if isinstance(answer, dict) and answer.get("verified") is True:
                        user = answer.get("user") or {}
                        email = user.get("email", "") if isinstance(user, dict) else ""
                        token = sessions.issue(email)
                        headers.append((b"set-cookie",
                                        _cookie_header(scope, token, _max_age_secs())))
                        logger.info("signed in: %s", email or "(no email)")
                await send({**start, "headers": headers})
                await send({"type": "http.response.body", "body": body})
                return
            await send(message)

        await self.app(scope, receive, capture)


router = APIRouter(prefix="/api/v1/session", tags=["session"])


def _state(request: Request, s: dict | None) -> dict:
    local = is_local(request.scope)
    answer = {"signedIn": bool(s) or local,
              "idleMinutes": settings.ui_session_idle_minutes,
              "promptSecs": PROMPT_SECS, "reportSecs": REPORT_SECS,
              "remainingSecs": remaining_secs(s) if s else None}
    if not answer["signedIn"] and sessions.replaced(_cookie(request.scope)):
        answer["reason"] = REPLACED
    return answer


@router.get("")
def session_state(request: Request) -> dict:
    return _state(request, session_of(request))


@router.post("/activity")
def session_activity(request: Request) -> dict:
    return _state(request, sessions.touch(_cookie(request.scope)))


@router.delete("")
def sign_out(request: Request) -> JSONResponse:
    sessions.revoke(_cookie(request.scope))
    resp = JSONResponse({"signedIn": False})
    resp.headers.append("set-cookie",
                        _cookie_header(request.scope, "", 0).decode("latin-1"))
    return resp
