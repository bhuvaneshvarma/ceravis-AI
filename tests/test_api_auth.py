"""
The API sign-in gate (edge/api/auth.py) — every rule it enforces, driven with
raw ASGI requests (no web server, no browser):

  * a protected route answers 401 without a session, a public route does not;
    the route list (/docs, /openapi.json), outside the gate, is off on every device
  * this device calling itself passes only with the device's local key (bare
    loopback reads the health surface, nothing else); never through the tunnel
  * the session cookie is Secure on every HTTPS page (tunnel and LAN listener)
  * the cloud routes (edge_id-checked in their own handlers) are not blocked
  * the sign-in answer {verified: true} gets a session cookie, {verified: false}
    does not — and the cookie then opens protected routes
  * through the tunnel the cookie is Secure and bound to /<edge_id>/
  * ONE sign-in at a time: a newer one ends the others, which are told why
  * the idle limit signs a browser out; polling does not keep it alive, a user
    action does; no session outlives UI_SESSION_MAX_HOURS
  * sign-out revokes; a websocket without a session is closed with 4401
  * the session file holds only token digests, never a token
  * the PAGES: only the sign-in and first-run pages open without a sign-in;
    any other page redirects to the sign-in page (same /<edge_id> prefix)
  * no bench-only open door (UI_TESTING_OPEN, the AI switch from the LAN,
    LIVE_TRUSTED_MACS) exists on any device any more (owner, 2026-12-14)

Run:  PYTHONPATH=edge python tests/test_api_auth.py
"""
from __future__ import annotations

import asyncio
import json
import os
import stat
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "edge"))

from config.settings import settings                      # noqa: E402

_TMP = tempfile.mkdtemp(prefix="ceravis-auth-")
settings.data_dir = _TMP

from api import auth                                       # noqa: E402
from api.control_auth import FLEET_EDGE_KEY                # noqa: E402
from common.local_key import HEADER as LOCAL_KEY_HEADER, local_key  # noqa: E402

failures: list[str] = []


def check(label: str, ok: bool, detail: str = "") -> None:
    print(f"  {'ok  ' if ok else 'FAIL'}  {label}{('  — ' + detail) if detail else ''}")
    if not ok:
        failures.append(label)


async def _app(scope, receive, send):
    """Stand-in for the real app: answers 200, and for the verify route the
    body the test asked for."""
    if scope["type"] == "websocket":
        await send({"type": "websocket.accept"})
        return
    body = scope.get("_answer", b'{"ok": true}')
    await send({"type": "http.response.start", "status": 200,
                "headers": [(b"content-type", b"application/json")]})
    await send({"type": "http.response.body", "body": body})


auth._device_subnets = lambda: []      # this test decides the device's networks
gate = auth.SessionGate(_app)


def call(path, method="GET", client="192.168.0.20", cookie=None, headers=(),
         fleet=None, answer=None, kind="http"):
    scope = {"type": kind, "path": path, "method": method,
             "client": (client, 50000), "headers": list(headers)}
    if cookie:
        scope["headers"].append((b"cookie", f"{auth.COOKIE}={cookie}".encode()))
    if fleet:
        scope[FLEET_EDGE_KEY] = fleet
    if answer is not None:
        scope["_answer"] = json.dumps(answer).encode()
    sent = []

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message):
        sent.append(message)

    asyncio.run(gate(scope, receive, send))
    start = next((m for m in sent if m["type"] == "http.response.start"), None)
    status = start["status"] if start else None
    hdrs = dict((k.decode(), v.decode()) for k, v in (start or {}).get("headers", []))
    closed = next((m["code"] for m in sent if m["type"] == "websocket.close"), None)
    return status, hdrs, closed


def token_of(set_cookie: str) -> str:
    return set_cookie.split(";")[0].split("=", 1)[1]


print("\n1. closed by default")
check("a protected route without a session -> 401",
      call("/api/v1/cameras")[0] == 401)
for p, m in (("/api/v1/account/request-otp", "POST"), ("/api/v1/account/verify", "POST"),
             ("/api/v1/session", "GET"), ("/api/v1/setup/state", "GET"),
             ("/api/v1/account", "GET")):
    check(f"public: {m} {p}", call(p, m, answer={"verified": False})[0] == 200)
check("a CORS pre-flight is never blocked", call("/api/v1/cameras", "OPTIONS")[0] == 200)
_env = {k.strip(): v.strip().lower() for k, _, v in
        (l.partition("=") for l in (ROOT / "edge/infra/env/jetson.env").read_text(encoding="utf-8").splitlines()
         if "=" in l and not l.lstrip().startswith("#"))}
check("the route list (/docs, /openapi.json) is outside the gate, so every device keeps it off "
      "(jetson.env and the default; owner, 2026-12-04)",
      _env.get("API_DOCS_ENABLED", "false") in ("false", "0", "no", "off")
      and type(settings).model_fields["api_docs_enabled"].default is False,
      _env.get("API_DOCS_ENABLED", "(not set)"))

print("\n2. this device calling itself")
KEY = [(LOCAL_KEY_HEADER.lower().encode(), local_key.ensure().encode())]
check("loopback WITH the device's local key -> allowed",
      call("/api/v1/cameras", client="127.0.0.1", headers=KEY)[0] == 200)
check("loopback without the key -> 401 (reaching 127.0.0.1 proves nothing)",
      call("/api/v1/cameras", client="127.0.0.1")[0] == 401)
check("loopback with a wrong key -> 401",
      call("/api/v1/cameras", client="127.0.0.1",
           headers=[(KEY[0][0], b"x" * 43)])[0] == 401)
check("loopback without the key may still READ the health surface (a local agent)",
      call("/api/v1/system/status", client="127.0.0.1")[0] == 200)
check("…read only", call("/api/v1/system/status", "POST", client="127.0.0.1")[0] == 401)
check("the LAN never gets that read", call("/api/v1/system/status")[0] == 401)
check("loopback THROUGH the tunnel (/<edge_id> prefix) -> 401, key or not",
      call("/api/v1/system/status", client="127.0.0.1", fleet="E1", headers=KEY)[0] == 401)
check("loopback carrying X-Forwarded-For (the cloud proxy) -> 401",
      call("/api/v1/system/status", client="127.0.0.1",
           headers=[(b"x-forwarded-for", b"1.2.3.4")] + KEY)[0] == 401)
key_file = Path(_TMP) / "local.key"
check("the key lives in the data folder", key_file.read_text().strip() == KEY[0][1].decode())
if os.name == "posix":
    check("…owner-only (0600)", stat.S_IMODE(key_file.stat().st_mode) == 0o600)
check("it is kept across restarts", auth.local_key.ensure() == KEY[0][1].decode())

print("\n3. the cloud routes keep their own edge_id check")
for p, m in (("/api/v1/cameras/ptz", "POST"), ("/api/v1/cameras/control", "POST"),
             ("/api/v1/recordings/timeline", "GET"),
             ("/api/v1/recordings/LOUNGE/playback.m3u8", "GET"),
             ("/api/v1/recordings/LOUNGE/session/k/playback.m3u8", "GET"),
             ("/api/v1/recordings/LOUNGE/session/k/segment/a.ts", "GET"),
             ("/api/v1/talkback/cameras", "GET"), ("/api/v1/talkback/LOUNGE/test", "POST")):
    check(f"cloud: {m} {p}", call(p, m)[0] == 200)
check("…but a UI-only camera route is still protected",
      call("/api/v1/cameras/LOUNGE/ptz", "POST")[0] == 401)

print("\n4. signing in")
st, h, _ = call("/api/v1/account/verify", "POST", answer={"verified": False})
check("verified: false -> no cookie", "set-cookie" not in h)
st, h, _ = call("/api/v1/account/verify", "POST",
                answer={"verified": True, "user": {"email": "a@b.c"}})
cookie = h.get("set-cookie", "")
check("verified: true -> a session cookie", cookie.startswith(auth.COOKIE + "="))
check("cookie is HttpOnly + SameSite=Strict, path /",
      "HttpOnly" in cookie and "SameSite=Strict" in cookie and "Path=/;" in cookie)
check("on the LAN it is not marked Secure (plain http)", "Secure" not in cookie)
tok = token_of(cookie)
check("the cookie opens a protected route", call("/api/v1/cameras", cookie=tok)[0] == 200)
check("a made-up token does not", call("/api/v1/cameras", cookie="x" * 43)[0] == 401)
check("the cookie lives UI_SESSION_MAX_HOURS (12 h by default), never 30 days",
      f"Max-Age={12 * 3600}" in cookie and settings.ui_session_max_hours == 12, cookie)
st, h, _ = call("/api/v1/account/verify", "POST", fleet="EDGE42",
                answer={"verified": True, "user": {}})
fc = h.get("set-cookie", "")
check("through the tunnel: Secure, bound to /<edge_id>/",
      "Secure" in fc and "Path=/EDGE42/" in fc, fc)
lan_tls = auth._cookie_header({"scheme": "https"}, "t", 60).decode()
check("on the LAN's HTTPS listener: Secure too", "Secure" in lan_tls and "Path=/;" in lan_tls)

print("\n4b. one sign-in at a time (owner, 2026-12-14)")
check("the newer sign-in (through the tunnel) ended the first browser's session",
      call("/api/v1/cameras", cookie=tok)[0] == 401
      and call("/api/v1/cameras", cookie=token_of(fc))[0] == 200)
import asyncio as _aio                                       # noqa: E402
_sent = []


async def _rx():
    return {"type": "http.request", "body": b"", "more_body": False}


async def _tx(m):
    _sent.append(m)
_aio.run(gate({"type": "http", "path": "/api/v1/cameras", "method": "GET",
               "client": ("192.168.0.20", 1),
               "headers": [(b"cookie", f"{auth.COOKIE}={tok}".encode())]}, _rx, _tx))
told = json.loads(b"".join(m.get("body", b"") for m in _sent if m["type"] == "http.response.body"))
check("…and that browser is told why (its page shows it on the sign-in screen)",
      told.get("signin") is True and told.get("reason") == auth.REPLACED, str(told))
from starlette.requests import Request          # noqa: E402
st = auth.session_state(Request({"type": "http", "client": ("192.168.0.20", 1),
                                 "headers": [(b"cookie", f"{auth.COOKIE}={tok}".encode())]}))
check("…the session check says so too", st["signedIn"] is False and st["reason"] == auth.REPLACED)
check("a browser never signed in gets no such reason",
      "reason" not in auth.session_state(Request({"type": "http", "client": ("1.1.1.1", 1),
                                                  "headers": []})))
check("the session file holds ONE sign-in", len(auth.sessions._sessions) == 1)
st, h, _ = call("/api/v1/account/verify", "POST", answer={"verified": True, "user": {"email": "a@b.c"}})
tok = token_of(h["set-cookie"])

print("\n5. idle limit")
settings.ui_session_idle_minutes = 1
check("fresh session passes", call("/api/v1/cameras", cookie=tok)[0] == 200)
digest = auth._digest(tok)
auth.sessions._sessions[digest]["active"] = time.time() - 50
for _ in range(3):
    call("/api/v1/cameras", cookie=tok)                   # polling
check("polling does not extend it",
      auth.sessions._sessions[digest]["active"] < time.time() - 45)
auth.sessions.touch(tok)                                    # a click
check("a user action does", auth.sessions._sessions[digest]["active"] > time.time() - 2)
grace = auth.PROMPT_SECS + auth.REPORT_SECS
auth.sessions._sessions[digest]["active"] = time.time() - 60 - grace + 5
check("past the limit but inside the 'still watching?' window -> still signed in",
      call("/api/v1/cameras", cookie=tok)[0] == 200)
check("…and the page is told it is time to ask",
      auth.remaining_secs(auth.sessions._sessions[digest]) == 0)
st = auth._state(Request({"type": "http", "client": ("192.168.0.20", 1), "headers": []}),
                 auth.sessions._sessions[digest])
check("the page learns the question's length and the report interval",
      st["promptSecs"] == 15 and st["reportSecs"] == 30 and st["idleMinutes"] == 1)
auth.sessions._sessions[digest]["active"] = time.time() - 60 - grace - 1
check("no answer either -> 401", call("/api/v1/cameras", cookie=tok)[0] == 401)
settings.ui_session_idle_minutes = 0
st, h, _ = call("/api/v1/account/verify", "POST", answer={"verified": True})
tok2 = token_of(h["set-cookie"])
auth.sessions._sessions[auth._digest(tok2)]["active"] = time.time() - 86400
check("limit 0 -> a day idle still signed in",
      call("/api/v1/cameras", cookie=tok2)[0] == 200)
auth.sessions._sessions[auth._digest(tok2)]["created"] = time.time() - 12 * 3600 - 1
check("…but never past UI_SESSION_MAX_HOURS", call("/api/v1/cameras", cookie=tok2)[0] == 401)
st, h, _ = call("/api/v1/account/verify", "POST", answer={"verified": True})
tok2 = token_of(h["set-cookie"])
settings.ui_session_idle_minutes = 15
_env_idle = _env.get("UI_SESSION_IDLE_MINUTES")
check("every device: 15 idle minutes, 12 hours at most (jetson.env and the defaults; the "
      "bench's 12 h idle lives only in its own drop-in)",
      _env_idle == "15" and _env.get("UI_SESSION_MAX_HOURS") == "12"
      and type(settings).model_fields["ui_session_idle_minutes"].default == 15
      and type(settings).model_fields["ui_session_max_hours"].default == 12, str(_env_idle))

print("\n6. sign-out, websockets, storage")
auth.sessions.revoke(tok2)
check("after sign-out the cookie is dead", call("/api/v1/cameras", cookie=tok2)[0] == 401)
_, _, code = call("/api/v1/some/socket", kind="websocket")
check("a websocket without a session is closed 4401", code == 4401)
raw = (Path(_TMP) / "ui_sessions.json").read_text()
check("the session file never holds a token", tok not in raw and tok2 not in raw)
if os.name == "posix":
    check("…and is owner-only",
          stat.S_IMODE((Path(_TMP) / "ui_sessions.json").stat().st_mode) == 0o600)
fresh = auth.SessionStore()
st, h, _ = call("/api/v1/account/verify", "POST", answer={"verified": True})
tok3 = token_of(h["set-cookie"])
check("sessions survive a restart (a new store reads them back)",
      fresh.check(tok3) is not None)

print("\n7. the pages (S1, owner 2026-12-14)")
st, h, _ = call("/ui/live.html")
check("a page without a sign-in -> a redirect to the sign-in page, back here after",
      st == 302 and h.get("location") == "/ui/login.html?next=live.html", str((st, h)))
st, h, _ = call("/ui/live.html", client="127.0.0.1", fleet="E7")
check("…through the tunnel, to this home's own sign-in page",
      st == 302 and h.get("location") == "/E7/ui/login.html?next=live.html", str(h))
for page in ("/ui/setup.html", "/ui/cameras.html", "/ui/zones.html", "/ui/", "/ui",
             "/ui/ui-testing/monitor.html", "/ui/x/../live.html", "/ui/LIVE.HTML",
             "/ui/live.html.bak", "/ui/data.json"):
    check(f"gated: {page}", call(page)[0] == 302)
st, h, _ = call("/ui/ui-testing/monitor.html")
check("a bench console returns to itself after sign-in",
      h.get("location") == "/ui/login.html?next=ui-testing/monitor.html", str(h))
check("an odd page name is never handed to the sign-in page",
      call("/ui/a%22b.html")[1].get("location") == "/ui/login.html")
for page in ("/ui/login.html", "/ui/welcome.html"):
    st, h, _ = call(page)
    check(f"public: {page}, sent no-store", st == 200 and h.get("cache-control") == "no-store")
for asset in ("/ui/ceravis.js", "/ui/fleet-prefix.js", "/ui/ceravis.css", "/ui/favicon.png",
              "/ui/login-hero-ai.svg"):
    check(f"asset, no data: {asset}", call(asset)[0] == 200)
st, h, _ = call("/ui/live.html", cookie=tok3)
check("signed in: the page opens, sent no-store (Back after a sign-out asks again)",
      st == 200 and h.get("cache-control") == "no-store")
check("the device itself (its local key) opens a page",
      call("/ui/live.html", client="127.0.0.1", headers=KEY)[0] == 200)
check("a signed-out browser is sent away again",
      auth.sessions.revoke(tok3) is None and call("/ui/live.html", cookie=tok3)[0] == 302)

print("\n8. no bench-only open door on any device (S2, S3, owner 2026-12-14)")
import ipaddress                                      # noqa: E402
auth._device_subnets = lambda: [ipaddress.ip_network("192.168.0.0/24"),
                                ipaddress.ip_network("10.42.0.0/24")]
for p, m in (("/api/v1/ai/switch", "PUT"), ("/api/v1/ai/switch", "GET"),
             ("/api/v1/ai/state", "GET"), ("/api/v1/recordings/state", "GET"),
             ("/api/v1/cloud/activity", "GET"), ("/api/v1/logs/incoming", "GET"),
             ("/api/v1/cameras/status", "GET"), ("/api/v1/system/status", "GET")):
    check(f"needs a sign-in, from the device's own LAN and hotspot too: {m} {p}",
          call(p, m, client="192.168.0.20")[0] == 401 and call(p, m, client="10.42.0.7")[0] == 401
          and call(p, m, client="127.0.0.1", fleet="E1")[0] == 401)
auth._device_subnets = lambda: []
fields = type(settings).model_fields
check("the switches are gone from the code (UI_TESTING_OPEN, LIVE_TRUSTED_MACS)",
      "ui_testing_open" not in fields and "live_trusted_macs" not in fields)
src = "".join(f.read_text(encoding="utf-8") for f in (ROOT / "edge").rglob("*.py"))
check("…and from every module", "ui_testing_open" not in src and "live_trusted_macs" not in src)
check("the bench consoles are not in git: the folder is ignored",
      "/edge/static/ui-testing/" in (ROOT / ".gitignore").read_text(encoding="utf-8"))
seal = (ROOT / "setup" / "seal.sh").read_text(encoding="utf-8")
check("seal.sh strips a bench's own settings from the unit's drop-ins",
      "/UI_SESSION_IDLE_MINUTES|UI_TESTING_OPEN|LIVE_TRUSTED_MACS/d" in seal)
from api.camera_routes import list_cameras      # noqa: E402
from schemas.cameras import Camera              # noqa: E402
import api.camera_routes as _cr                 # noqa: E402
cam = Camera(room_name="Lounge", camera_id="LOUNGE", camera_name="Lounge cam",
             rtsp_url="rtsp://admin:S3cret@10.42.0.250:554/s0")
_real = _cr.camera_config.get_all
_cr.camera_config.get_all = lambda: [cam]
listed = list_cameras()
check("signed in: the camera record without its login (owner, 2026-12-18)",
      len(listed) == 1 and listed[0].rtsp_url == "rtsp://10.42.0.250:554/s0"
      and listed[0].onvif_password is None
      and listed[0].model_dump(exclude={"rtsp_url", "onvif_username", "onvif_password"})
      == cam.model_dump(exclude={"rtsp_url", "onvif_username", "onvif_password"}))
check("...the stored record keeps it", cam.rtsp_url == "rtsp://admin:S3cret@10.42.0.250:554/s0")
_cr.camera_config.get_all = _real

print("\n9. the routes no screen uses are gone (S7, owner 2026-12-14)")
from main import app                                         # noqa: E402
_spec = app.openapi()["paths"]                               # every HTTP route, by method
paths = set(_spec)
for gone in ("/api/v1/network/hotspot", "/api/v1/metrics", "/api/v1/events",
             "/api/v1/recipients", "/api/v1/cloud/outbox", "/api/v1/ai/stillness",
             "/api/v1/cameras/{camera_id}/status", "/api/v1/cameras/{camera_id}/frame",
             "/api/v1/cameras/{camera_id}/time"):
    check(f"gone: {gone}", gone not in paths)
methods = {(m.upper(), path) for path, ops in _spec.items() for m in ops}
check("gone: GET and PUT /api/v1/cameras/{camera_id} (DELETE stays: the Cameras page)",
      ("GET", "/api/v1/cameras/{camera_id}") not in methods
      and ("PUT", "/api/v1/cameras/{camera_id}") not in methods
      and ("DELETE", "/api/v1/cameras/{camera_id}") in methods)
for kept in ("/api/v1/setup/state", "/api/v1/cameras/{camera_id}/snapshot",
             "/api/v1/cameras/{camera_id}/ptz", "/api/v1/recordings/timeline",
             "/api/v1/talkback/health", "/api/v1/system/reboot", "/api/v1/ai/switch"):
    check(f"kept: {kept}", kept in paths)
check("the hotspot page is gone, the hotspot itself stays (setup/install_hotspot.sh)",
      not (ROOT / "edge/static/hotspot.html").exists()
      and (ROOT / "setup/install_hotspot.sh").exists()
      and "hotspot" not in (ROOT / "edge/static/ceravis.js").read_text(encoding="utf-8"))

print("\nthe edge_id check never tells a caller the device's edge_id")
from fastapi import HTTPException                           # noqa: E402
from api.control_auth import EDGE_ID_MISMATCH, check_edge_id  # noqa: E402
_real_edge, settings.edge_id = settings.edge_id, "ce7k2m9xq4w8n3"


def refused(value, scope=None):
    try:
        check_edge_id(value, scope)
    except HTTPException as exc:
        return exc.status_code, str(exc.detail)
    return None


wrong = refused("ce7k2m9xq4w8n4")
check("a wrong edge_id: 409 with one fixed message — neither this device's edge_id nor the "
      "value sent", wrong == (409, EDGE_ID_MISMATCH)
      and "ce7k2m9xq4w8n3" not in wrong[1] and "ce7k2m9xq4w8n4" not in wrong[1], str(wrong))
check("...a missing one: 401; the right one, or the fleet prefix: in",
      refused("") == (401, "edgeId required") and refused("ce7k2m9xq4w8n3") is None
      and refused(None, {FLEET_EDGE_KEY: "ce7k2m9xq4w8n3"}) is None)
src = "".join((ROOT / "edge/api" / f).read_text(encoding="utf-8")
              for f in ("control_auth.py", "camera_routes.py"))
check("no refusal or rejection log is built from the device's own edge_id",
      "this device is" not in src)
settings.edge_id = _real_edge

print()
if failures:
    print(f"{len(failures)} check(s) FAILED:")
    for f in failures:
        print(f"  - {f}")
    sys.exit(1)
print("All API sign-in checks passed.")
