"""
Who may call this device's API and open its pages — enforced on the SERVER, for
every request.

Before this, the email + one-time-code sign-in existed only in the browser (a
note in localStorage), and the API answered anyone who could reach it: on the
home Wi-Fi, on the camera hotspot, or through the tunnel with the edge_id in
the URL. Now one gate in front of every /api route decides, closed by default:

  * a SIGNED-IN browser  — the session cookie this module issues the moment the
                           sign-in endpoint answers verified: true;
  * this device ITSELF   — loopback callers that did not come through the
                           tunnel (tools.status, scripts, a local agent);
  * the CLOUD routes     — the endpoints the app server and the carers' app call
                           (PTZ, camera control, recordings, talk-back), which
                           authenticate in their own handler: the edge_id match
                           and the access token (api/control_auth.authorize);
  * the MEDIA hook       — MediaMTX asking whether a viewer may watch
                           (api/control_auth.media_auth): from this device
                           itself only, never through the tunnel or the LAN;
  * the PUBLIC routes    — the sign-in endpoints themselves, the health check,
                           the session check and the first-run setup status.

Everything else gets 401. A new route is protected without anyone remembering
to protect it. No device opens anything more than this — not the bench either
(owner, 2026-12-14: what only a bench needs never lives in the code).

The PAGES under /ui are gated the same way: a page (.html, or a folder) opens
only for a signed-in browser — the sign-in page and the first-run status screen
(_PUBLIC_PAGES) excepted; any other page answers with a redirect to the sign-in
page. Scripts, styles and pictures stay public (the sign-in page needs them;
they hold no data). Pages are sent no-store, so the Back button after a
sign-out asks the server again instead of showing a copy.

The sign-in flow itself is untouched: the session is attached to the verify
endpoint's own answer, so how the edge_id is fetched, saved and applied does not
change at all.

Sessions: a random 256-bit token in an HttpOnly, SameSite=Strict cookie, stored
only as its SHA-256 (data/ui_sessions.json, 0600), surviving a service restart.
ONE sign-in at a time: a new sign-in ends every other browser's session (that
browser is told why). A session ends after UI_SESSION_MAX_HOURS whatever
happens, and after UI_SESSION_IDLE_MINUTES without an action on the page (a
click, key, touch, scroll or mouse move — polling and a playing video are not
actions): the page asks "Are you still watching?" for PROMPT_SECS; no answer
signs the browser out (0 = never asks). Every device: 15 minutes idle, 12 hours
at most; the bench alone sets 12 hours idle in its own systemd drop-in.
"""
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
_SAVE_EVERY_SECS = 60.0             # activity bumps are written at most this often
# The idle limit as the page and this server share it: the page asks for
# PROMPT_SECS once the limit is reached, and reports actions at most every
# REPORT_SECS — so the server itself refuses a session only after the limit
# plus both, never underneath an open question.
PROMPT_SECS = 15
REPORT_SECS = 30


def _idle_secs() -> float:
    """No action for this long = the page asks; 0 = never."""
    return max(0.0, float(settings.ui_session_idle_minutes) * 60.0)


def _max_age_secs() -> int:
    """The hard ceiling on any session, idle limit or not."""
    return max(60, int(float(settings.ui_session_max_hours) * 3600))


# What a browser that was signed out by ANOTHER sign-in is told, for an hour.
REPLACED = "Signed out: this console was signed in on another browser."
_REPLACED_KEEP_SECS = 3600.0

_PUBLIC = [
    ("GET", r"/api/v1/session"), ("POST", r"/api/v1/session/activity"),
    ("DELETE", r"/api/v1/session"),
    ("POST", r"/api/v1/account/(request-otp|verify)"),
    ("GET", r"/api/v1/account"),            # reduced answer unless signed in
    ("GET", r"/api/v1/setup/state"),        # first-run status; reduced once set up
    ("POST", r"/api/v1/media/token"),       # a signed-in console only: 403 otherwise
    ("POST", r"/api/v1/media/whep/.+"),     # own network only; MediaMTX judges the token
]
# Authenticated inside each handler: the edge_id match and the access token
# (api/control_auth.authorize).
_CLOUD = [
    ("POST", r"/api/v1/cameras/(ptz|control)"),
    ("GET", r"/api/v1/recordings/(status|timeline)"),
    ("GET", r"/api/v1/recordings/[^/]+/(timeline|playback\.m3u8|snapshot)"),
    # A playback session's own key opens these (recording.playback_sessions).
    ("GET", r"/api/v1/recordings/[^/]+/session/[^/]+/(playback\.m3u8|segment/[^/]+)"),
    ("GET", r"/api/v1/talkback"),
    ("*", r"/api/v1/talkback/(cameras|log|health|credential|check)"),
    ("*", r"/api/v1/talkback/[^/]+/(credential|test|stream)"),
]
# What a loopback caller WITHOUT the local key may still read: the health
# surface (for a device agent) and the pipeline's own metrics
# (an operator measuring on the device) — read-only, nothing else.
_LOCAL_READ = [("GET", r"/api/v1/system/(status|health)")]
_PUBLIC_RE = [(m, re.compile(p + r"/?")) for m, p in _PUBLIC]
_LOCAL_READ_RE = [(m, re.compile(p + r"/?")) for m, p in _LOCAL_READ]
_CLOUD_RE = [(m, re.compile(p + r"/?")) for m, p in _CLOUD]
# MediaMTX's question "may this viewer watch?" (authHTTPAddress) — it comes from
# this device itself; _loopback already refuses a tunnel or LAN caller.
_MEDIA_HOOK_RE = [("POST", re.compile(r"/api/v1/media/auth/?"))]
_LOOPBACK = {"127.0.0.1", "::1", "localhost"}
# Pages anyone may open: the sign-in page and the first-run status screen
# (welcome.html reads only GET /setup/state, reduced once the device is set up).
_PUBLIC_PAGES = {"/ui/login.html", "/ui/welcome.html"}
# What under /ui is not a page: public, it holds no data.
# A page the sign-in page may return to: a plain relative name on this device.
_NEXT_RE = re.compile(r"(?:[a-z0-9-]+/)?[a-z0-9-]+\.html")
_ASSET_RE = re.compile(r".+\.(js|css|png|svg|ico|jpg|jpeg|webp|woff2?)", re.IGNORECASE)
_SUBNETS_TTL_SECS = 60.0
_subnets: tuple[float, list] = (0.0, [])


def _matches(rules, method: str, path: str) -> bool:
    return any((m == "*" or m == method) and rx.fullmatch(path) for m, rx in rules)


def _digest(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


class SessionStore:
    """Signed-in browsers, by token digest. Thread-safe; persisted so a service
    restart does not sign everyone out."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._sessions: dict[str, dict] = {}
        # Digests ended by a newer sign-in -> when (memory only, an hour): what
        # that browser is told when it next asks.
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
        """A new sign-in — the ONLY one: every other browser's session ends."""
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
        """Was this browser signed out by a newer sign-in (within the hour)?"""
        if not token:
            return False
        with self._lock:
            t = self._replaced.get(_digest(token))
        return t is not None and time.time() - t < _REPLACED_KEEP_SECS

    def check(self, token: str | None) -> dict | None:
        """The live session for this token, or None. Reading never extends it."""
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
        """A user action (click, key, page open) — restart the idle clock."""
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
        """End every sign-in (the care recipient left the device); the number ended."""
        with self._lock:
            self._load()
            ended = len(self._sessions)
            self._sessions = {}
            if ended:
                self._save()
            return ended


sessions = SessionStore()


def remaining_secs(s: dict) -> int | None:
    """Seconds until the page asks "still watching?" (None = no limit)."""
    idle = _idle_secs()
    if idle <= 0:
        return None
    return max(0, int(s["active"] + idle - time.time()))


# ---- request helpers --------------------------------------------------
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
    """A request from this device itself — never one that came in through the
    tunnel (frpc also connects from loopback, but tunnel requests carry the
    /<edge_id> prefix and the cloud proxy's X-Forwarded-For)."""
    client = (scope.get("client") or ("", 0))[0]
    return (client in _LOOPBACK and FLEET_EDGE_KEY not in scope
            and _header(scope, b"x-forwarded-for") is None)


def _device_subnets() -> list:
    """The IPv4 networks this device is ON (its LAN, its hotspot) — read from
    the interfaces, refreshed every minute; none where they cannot be read."""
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
    """The caller is DIRECTLY on one of this device's own networks: judged by
    the connection itself, never a header, and never a tunnel request (those
    carry the fleet prefix or the cloud proxy's X-Forwarded-For)."""
    if FLEET_EDGE_KEY in scope or _header(scope, b"x-forwarded-for") is not None:
        return False
    try:
        ip = ipaddress.ip_address((scope.get("client") or ("", 0))[0])
    except ValueError:
        return False
    return not ip.is_loopback and any(ip in net for net in _device_subnets())


def is_local(scope: dict) -> bool:
    """This device calling itself WITH the device's local key (common/
    local_key) — our own tools and scripts. Reaching 127.0.0.1 alone proves
    nothing (any process on the box can, and so can a browser opened on the
    device), so without the key a loopback caller signs in like anyone else;
    only the read-only health surface (_LOCAL_READ) is open to it."""
    return _loopback(scope) and local_key.matches(
        _header(scope, LOCAL_KEY_HEADER.lower().encode("latin-1")))


def session_of(request: Request) -> dict | None:
    return sessions.check(_cookie(request.scope))


def signed_in(request: Request) -> bool:
    return is_local(request.scope) or session_of(request) is not None


def _cookie_header(scope: dict, token: str, max_age: int) -> bytes:
    """Path-scoped: through the tunnel every home shares one domain, so the
    cookie is bound to THIS home's /<edge_id>/ path (the edge_id as it stands
    AFTER sign-in, so a care-recipient switch keeps the browser signed in)."""
    fleet = FLEET_EDGE_KEY in scope
    path = "/"
    if fleet:
        from config.account_config import effective_edge_id
        path = f"/{effective_edge_id() or scope[FLEET_EDGE_KEY]}/"
    # Secure wherever the page itself is: the tunnel (the fleet domain's HTTPS)
    # and the LAN listener's HTTPS (serve.py) — never sent over plain HTTP then.
    secure = fleet or scope.get("scheme") in ("https", "wss")
    parts = [f"{COOKIE}={token}", f"Path={path}", f"Max-Age={max_age}",
             "HttpOnly", "SameSite=Strict"] + (["Secure"] if secure else [])
    return "; ".join(parts).encode("latin-1")


# ---- the gate (pure ASGI, inside the fleet-prefix strip) ---------------
def _page(path: str) -> bool:
    """A request under /ui for a PAGE (or a folder) rather than an asset."""
    return (path == "/ui" or path.startswith("/ui/")) and not _ASSET_RE.fullmatch(path)


def _no_store(send):
    """Send a page with Cache-Control: no-store."""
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
        """A page opens for a signed-in browser (or the device itself); anyone
        else is sent to the sign-in page — the same /<edge_id> prefix through
        the tunnel. The public pages open for everyone."""
        if (path.casefold() in _PUBLIC_PAGES or is_local(scope)
                or sessions.check(_cookie(scope)) is not None):
            return await self.app(scope, receive, _no_store(send))
        if scope["type"] != "http":
            return
        eid = scope.get(FLEET_EDGE_KEY)
        dest = f"/{eid}/ui/login.html" if eid else "/ui/login.html"
        page = path[len("/ui/"):]
        if _NEXT_RE.fullmatch(page):             # back to this page after sign-in
            dest += "?next=" + page
        await send({"type": "http.response.start", "status": 302,
                    "headers": [(b"location", dest.encode("latin-1")),
                                (b"cache-control", b"no-store"),
                                (b"content-length", b"0")]})
        await send({"type": "http.response.body", "body": b""})

    async def _verify(self, scope, receive, send):
        """Pass the sign-in through unchanged; if it answers verified: true,
        attach a fresh session cookie to that same answer."""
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


# ---- endpoints ----------------------------------------------------------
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
    """The page saw an action, or "still watching?" was answered — the idle
    clock starts over."""
    return _state(request, sessions.touch(_cookie(request.scope)))


@router.delete("")
def sign_out(request: Request) -> JSONResponse:
    sessions.revoke(_cookie(request.scope))
    resp = JSONResponse({"signedIn": False})
    resp.headers.append("set-cookie",
                        _cookie_header(request.scope, "", 0).decode("latin-1"))
    return resp
