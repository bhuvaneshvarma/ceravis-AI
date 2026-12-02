#!/usr/bin/env python3
"""
3A — access tokens for the cloud's actions on this device (api/control_auth).

Tokens here are built by THIS test from the written rule (JWT, HS256, key =
HMAC-SHA256(device key, "ceravis-access-v1")) — not by the edge's own code — so
the edge is held to the rule the app server will implement.

  1. the token rule: a valid token opens its action on this device; a wrong
     signature, another algorithm ("none" too), an expired or too-long token,
     another device, another action, another camera, a used one-time token,
     a device with no key or a renewed key — each refused;
  2. where a token travels: Authorization: Bearer, else ?access_token=;
  3. the switch ACCESS_TOKENS: off = the edge_id alone as before; optional =
     a token when sent must be valid, none still works; required = no token, no
     action (the device's own signed-in console counts); the address check
     comes first; refusals say one fixed sentence; every way in is counted;
  4. live video: MediaMTX's hook — its own RTSP readers and API pass, outside
     publishing / playback never, WebRTC and HLS viewers judged like every
     action; the console's own live token; the hook reachable from the device
     itself only; mediamtx.yml asks the hook only when the switch is on;
  5. the routes: playback carries a link token onto its segments; PTZ and
     talk-back refuse a bad token with the right answer;
  6. a bench's fixed live token (ACCESS_LIVE_TOKEN_SHA256): it opens live video
     on every camera and nothing else; set, live video without a token is
     refused while every other action keeps its rule; counted as "static";
     a refusal repeated within a minute is counted, logged once.

    python tests/test_access_tokens.py
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "edge"))
_TMP = Path(tempfile.mkdtemp(prefix="ceravis-access-"))
os.environ["DATA_DIR"] = str(_TMP)

from fastapi import HTTPException                                   # noqa: E402
from starlette.requests import Request                              # noqa: E402

from api import control_auth as ca                                  # noqa: E402
from common.device_identity import identity                         # noqa: E402
from config.settings import settings                                # noqa: E402
from integration import ceravis_api                                 # noqa: E402

FAILURES: list[str] = []


def check(label: str, ok: bool, detail: str = "") -> None:
    print(f"  {'ok  ' if ok else 'FAIL'}  {label}{('  — ' + detail) if detail else ''}")
    if not ok:
        FAILURES.append(label)


DEVICE_KEY = "25797315d0eb01a23b57c60b19f4e2c4def9cf364ee2cf93d1fc6dcfe9784fbb"   # dummy
EDGE = "EXAMPLE-edge-id-not-a-real-one"
ME = identity().name
settings.edge_id = EDGE
KEY_FILE = _TMP / ceravis_api.EDGE_KEY_FILE
KEY_FILE.write_text(DEVICE_KEY, encoding="utf-8")


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def token(claims: dict | None = None, *, key: str = DEVICE_KEY, alg: str = "HS256", **over) -> str:
    """A token as the app server makes it, from the written rule."""
    now = int(time.time())
    body = {"aud": ME, "act": "playback", "iat": now, "exp": now + 300, "sub": "carer-7"}
    body.update(claims or {})
    body.update(over)
    head = b64(json.dumps({"alg": alg, "typ": "JWT"}).encode())
    pay = b64(json.dumps(body).encode())
    k = hmac.new(key.encode(), b"ceravis-access-v1", hashlib.sha256).digest()
    sig = b64(hmac.new(k, f"{head}.{pay}".encode(), hashlib.sha256).digest())
    return f"{head}.{pay}.{sig}"


def refused(fn) -> str | None:
    try:
        fn()
    except ca.TokenError as exc:
        return str(exc)
    return None


# --------------------------------------------------------------------------
print("\n1. the token rule")
check("a valid playback token opens playback on this device",
      ca.verify_token(token(), "playback")["sub"] == "carer-7")
check("...a token for several actions opens each of them",
      ca.verify_token(token(act=["live", "playback"]), "live") is not None)
cases = {
    "another key (another device's, or forged)": lambda: ca.verify_token(token(key="0" * 64), "playback"),
    "a changed payload": lambda: ca.verify_token(
        ".".join([token().split(".")[0], b64(json.dumps({"aud": ME, "act": "playback", "iat": 1,
                                                          "exp": 9e9}).encode()), token().split(".")[2]]),
        "playback"),
    "alg none, no signature": lambda: ca.verify_token(token(alg="none").rsplit(".", 1)[0] + ".x", "playback"),
    "another algorithm (HS512 header)": lambda: ca.verify_token(token(alg="HS512"), "playback"),
    "expired over a minute ago": lambda: ca.verify_token(
        token(iat=int(time.time()) - 900, exp=int(time.time()) - 120), "playback"),
    "issued in the future": lambda: ca.verify_token(
        token(iat=int(time.time()) + 600, exp=int(time.time()) + 800), "playback"),
    "lives longer than 15 minutes": lambda: ca.verify_token(
        token(exp=int(time.time()) + 3600), "playback"),
    "a talk token that lives over 2 minutes": lambda: ca.verify_token(
        token(act="talk", jti="t1", exp=int(time.time()) + 600), "talk", once=True),
    "for another device": lambda: ca.verify_token(token(aud="ceravis-someone-else"), "playback"),
    "for another action (playback token used to talk)": lambda: ca.verify_token(
        token(exp=int(time.time()) + 60, jti="t2"), "talk", once=True),
    "for another camera": lambda: ca.verify_token(token(cam="KITCHEN"), "playback", "LIVING_ROOM"),
    "no exp": lambda: ca.verify_token(token(exp=None), "playback"),
    "not a token at all": lambda: ca.verify_token("abc", "playback"),
}
for label, fn in cases.items():
    why = refused(fn)
    check(f"refused: {label}", why is not None, why or "ACCEPTED")
check("a camera token opens its camera (any spelling: 'living room' = LIVING_ROOM), '*' any",
      ca.verify_token(token(cam="living room"), "playback", "LIVING_ROOM") is not None
      and ca.verify_token(token(cam="*"), "playback", "KITCHEN") is not None)
talk = token(act="talk", jti="j-1", exp=int(time.time()) + 90)
check("a talk token opens ONE talk; the same token again is refused",
      ca.verify_token(talk, "talk", once=True) is not None
      and refused(lambda: ca.verify_token(talk, "talk", once=True)) == "already used")
check("...and a one-time token must carry a jti",
      refused(lambda: ca.verify_token(token(act="talk", exp=int(time.time()) + 90), "talk", once=True))
      is not None)
KEY_FILE.unlink()
check("a device with no key (no care recipient signed in yet) refuses every token",
      refused(lambda: ca.verify_token(token(), "playback")) is not None)
KEY_FILE.write_text("f" * 64, encoding="utf-8")
check("a renewed device key (a new care recipient) ends every older token",
      refused(lambda: ca.verify_token(token(), "playback")) == "signature does not match")
KEY_FILE.write_text(DEVICE_KEY, encoding="utf-8")
minted = ca.mint({"aud": ME, "act": "live", "iat": 1, "exp": 2})
head, pay, sig = minted.split(".")
rule_key = hmac.new(DEVICE_KEY.encode(), b"ceravis-access-v1", hashlib.sha256).digest()
check("a token the edge signs is one the RULE accepts (checked by this test's own code)",
      json.loads(base64.urlsafe_b64decode(head + "==")) == {"alg": "HS256", "typ": "JWT"}
      and json.loads(base64.urlsafe_b64decode(pay + "=" * (-len(pay) % 4)))["act"] == "live"
      and sig == b64(hmac.new(rule_key, f"{head}.{pay}".encode(), hashlib.sha256).digest()))


# --------------------------------------------------------------------------
print("\n2. where a token travels")


def scope(*, bearer: str | None = None, query: str = "", client: str = "203.0.113.9",
          fleet: bool = True, cookie: str | None = None, headers: list | None = None) -> dict:
    h = list(headers or [])
    if bearer:
        h.append((b"authorization", f"Bearer {bearer}".encode()))
    if cookie:
        h.append((b"cookie", f"ceravis_session={cookie}".encode()))
    s = {"type": "http", "method": "GET", "path": "/api/v1/recordings/status",
         "headers": h, "query_string": query.encode(), "client": (client, 1)}
    if fleet:
        s[ca.FLEET_EDGE_KEY] = EDGE
    return s


check("Authorization: Bearer <token>", ca.token_of(scope(bearer="abc")) == "abc")
check("?access_token=<token> (a WebSocket, an HLS link)",
      ca.token_of(scope(query="edge_id=x&access_token=abc")) == "abc")
check("a Basic header is not a token; nothing sent = None",
      ca.token_of(scope(headers=[(b"authorization", b"Basic dTpw")])) is None
      and ca.token_of(scope()) is None)


# --------------------------------------------------------------------------
print("\n3. the switch")


def allow(s, action="playback", edge=None, camera=None, once=False):
    try:
        return ca.authorize(s, action, edge, camera, once=once)
    except HTTPException as exc:
        return exc.status_code, exc.detail


bad = token(key="0" * 64)
settings.access_tokens = "off"
check("off: the edge_id alone, as before (even a bad token is not read)",
      allow(scope()) == "edge_id" and allow(scope(bearer=bad)) == "edge_id")
settings.access_tokens = "optional"
check("optional: no token -> let in the old way",
      allow(scope()) == "edge_id")
check("optional: a valid token -> in by token", allow(scope(bearer=token())) == "token")
r = allow(scope(bearer=bad))
check("optional: a token that is SENT must be valid -> 401, one fixed sentence (no reason, "
      "no edge_id, no token echoed)",
      r == (401, ca.TOKEN_REFUSED) and EDGE not in str(r) and bad not in str(r), str(r))
check("the address is checked first: a valid token on a wrong edge_id is 409",
      allow(scope(bearer=token(), fleet=False), edge="someone-else") == (409, ca.EDGE_ID_MISMATCH))
settings.access_tokens = "required"
check("required: no token -> 401 'access token required'",
      allow(scope()) == (401, ca.TOKEN_REQUIRED))
check("required: a valid token -> in", allow(scope(bearer=token())) == "token")
from api.auth import sessions                                         # noqa: E402
console = sessions.issue("care@example.com")
check("required: the device's own signed-in console needs no token (its session)",
      allow(scope(cookie=console)) == "session")
report = ca.access_report()
check("every way in is counted, per action, for /system/health",
      report["mode"] == "required"
      and {"token", "edge_id", "refused", "session"} <= set(report["since_start"]["playback"]),
      json.dumps(report))
settings.access_tokens = "optional"


# --------------------------------------------------------------------------
print("\n4. live video: MediaMTX's hook")
D = ca.media_decision
live = token(act="live", cam="LIVING_ROOM")
check("this device's own RTSP readers and publishers pass (RTSP is loopback-only)",
      D({"action": "read", "protocol": "rtsp", "path": f"{EDGE}/LIVING_ROOM"})
      and D({"action": "publish", "protocol": "rtsp", "path": "LIVING_ROOM-aac"}))
check("its API / metrics pass; publishing or playback from outside never",
      D({"action": "api"}) and D({"action": "metrics"})
      and not D({"action": "publish", "protocol": "webrtc", "path": "x"})
      and not D({"action": "playback", "protocol": "hls", "path": "x"}))
check("WHEP with Authorization: Bearer (MediaMTX hands it over as jwt=) -> watches",
      D({"action": "read", "protocol": "webrtc", "path": f"{EDGE}/LIVING_ROOM", "query": f"jwt={live}"}))
check("HLS with ?access_token= -> watches",
      D({"action": "read", "protocol": "hls", "path": f"{EDGE}/LIVING_ROOM",
         "query": f"access_token={live}"}))
check("a live token for one camera does not open another",
      not D({"action": "read", "protocol": "webrtc", "path": f"{EDGE}/KITCHEN", "query": f"jwt={live}"}))
check("a playback token does not open live video; a forged one never",
      not D({"action": "read", "protocol": "webrtc", "path": f"{EDGE}/LIVING_ROOM",
             "query": f"jwt={token()}"})
      and not D({"action": "read", "protocol": "webrtc", "path": f"{EDGE}/LIVING_ROOM",
                 "query": f"jwt={bad}"}))
check("optional: no token -> watches the old way; required: refused",
      D({"action": "read", "protocol": "webrtc", "path": f"{EDGE}/LIVING_ROOM", "query": ""})
      and (setattr(settings, "access_tokens", "required") or True)
      and not D({"action": "read", "protocol": "webrtc", "path": f"{EDGE}/LIVING_ROOM", "query": ""}))
settings.access_tokens = "optional"
own = ca.console_live_token(Request(scope(cookie=console, fleet=False)), {"camera": "LIVING_ROOM"})
check("the console's own live token (5 minutes) opens its camera and no other",
      own["expiresIn"] == 300
      and D({"action": "read", "protocol": "webrtc", "path": f"{EDGE}/LIVING_ROOM",
             "query": f"access_token={own['token']}"})
      and not D({"action": "read", "protocol": "webrtc", "path": f"{EDGE}/KITCHEN",
                 "query": f"access_token={own['token']}"}))
check("the hook answers 2xx = watch, 403 = not",
      ca.media_auth({"action": "read", "protocol": "rtsp"}).status_code == 204
      and ca.media_auth({"action": "publish", "protocol": "webrtc"}).status_code == 403)

from api.auth import SessionGate                                     # noqa: E402


def gate(path: str, *, client="127.0.0.1", fleet=False, method="POST", cookie=None) -> int:
    seen: list[int] = []

    async def app(scope_, receive, send):
        seen.append(200)

    async def send(message):
        if message["type"] == "http.response.start":
            seen.append(message["status"])

    s = {"type": "http", "method": method, "path": path, "headers": [], "client": (client, 1),
         "query_string": b""}
    if cookie:
        s["headers"].append((b"cookie", f"ceravis_session={cookie}".encode()))
    if fleet:
        s[ca.FLEET_EDGE_KEY] = EDGE
    asyncio.run(SessionGate(app)(s, None, send))
    return seen[0]


check("the hook is reachable from this device itself (MediaMTX)",
      gate("/api/v1/media/auth") == 200)
check("...never from the home network, never through the tunnel",
      gate("/api/v1/media/auth", client="192.168.0.50") == 401
      and gate("/api/v1/media/auth", fleet=True) == 401)
try:
    ca.console_live_token(Request(scope(fleet=False)), {"camera": "LIVING_ROOM"})
    unsigned = None
except HTTPException as exc:
    unsigned = exc.status_code
check("the console's live token needs the console's sign-in: without it 403, never the gate's "
      "'sign in' 401 (that signs a page out — the AI monitor opens without a sign-in on a bench)",
      gate("/api/v1/media/token", client="192.168.0.50") == 200 and unsigned == 403, str(unsigned))

from livestream import mediamtx_supervisor as sup                    # noqa: E402
settings.access_tokens = "off"
check("mediamtx.yml, off: no hook (MediaMTX's open default, as before)", sup._auth_lines() == [])
settings.access_tokens = "optional"
lines = sup._auth_lines()
check("mediamtx.yml, optional / required: every viewer asked; its API, metrics, pprof not",
      "authMethod: http" in lines and "authHTTPAddress: http://127.0.0.1:8000/api/v1/media/auth" in lines
      and {"- action: api", "- action: metrics", "- action: pprof"} <= set(lines), str(lines))


# --------------------------------------------------------------------------
print("\n5. the routes")
from api import camera_routes, recording_routes, talkback_routes   # noqa: E402

carried = {}
recording_routes._resolve_camera = lambda camera: type("Cam", (), {"camera_id": camera})()
recording_routes.record_path_name = lambda cam: cam.camera_id
recording_routes.recording_index.playlist = lambda path, since, uri_suffix="": (
    carried.update(suffix=uri_suffix) or "#EXTM3U\n#EXTINF:6,\nsegment/a.ts" + uri_suffix + "\n")
link = token(cam="LIVING_ROOM")
req = Request(scope(query=f"edge_id={EDGE}&access_token={link}"))
recording_routes.recording_playlist("LIVING_ROOM", req, edge_id=EDGE)
check("playback: a token given in the link rides on every segment link (with the edge_id)",
      carried["suffix"].startswith("?edge_id=") and f"access_token={link}" in carried["suffix"],
      carried["suffix"][:80])
recording_routes.recording_playlist("LIVING_ROOM", Request(scope(query=f"edge_id={EDGE}")), edge_id=EDGE)
check("...and no token in the link, none on the segments (as before)", carried["suffix"] == f"?edge_id={EDGE}")

logged = []
camera_routes.ptz_control.log = lambda ok, label, detail, status: logged.append((ok, detail, status))
try:
    camera_routes.ptz_by_label({"edgeId": EDGE, "cameraLabel": "LIVING_ROOM", "action": "move"},
                               Request(scope(bearer=bad, fleet=False)))
    ptz = None
except HTTPException as exc:
    ptz = (exc.status_code, exc.detail)
check("PTZ with a bad token: 401, and the rejection is on the device's PTZ log",
      ptz == (401, ca.TOKEN_REFUSED) and logged and logged[-1] == (False, f"rejected: {ca.TOKEN_REFUSED}", 401),
      f"{ptz} {logged[-1:]}")


class FakeSocket:
    def __init__(self, s):
        self.scope, self.sent, self.closed = s, [], None

    async def send_json(self, m):
        self.sent.append(m)

    async def close(self, code=1000, reason=""):
        self.closed = (code, reason)


class FakeLog:
    def answered(self, m):
        pass

    def closed(self, *a):
        pass


settings.talkback_enabled = True
ws = FakeSocket({**scope(query=f"access_token={bad}"), "type": "websocket"})
asyncio.run(talkback_routes._talk(ws, FakeLog(), "LIVING_ROOM", None, "c1", "Carer", "u1", "h"))
check("talk with a bad token: refused 'token', closed 4401 (unauthorized), before any sound",
      ws.sent and ws.sent[0]["code"] == "token" and ws.closed and ws.closed[0] == talkback_routes.WS_UNAUTHORIZED,
      f"{ws.sent[:1]} {ws.closed}")


# --------------------------------------------------------------------------
print("\n6. a bench's fixed live token")
import logging                                                       # noqa: E402

from pydantic import ValidationError                                 # noqa: E402

from config.settings import Settings                                 # noqa: E402

FIXED = "ceravis-bench-live-EXAMPLE-not-a-real-token"
settings.access_live_token_sha256 = hashlib.sha256(FIXED.encode()).hexdigest()
watch = {"action": "read", "protocol": "webrtc", "path": f"{EDGE}/LIVING_ROOM"}
check("WHEP with Authorization: Bearer <fixed token> -> watches, on every camera",
      D({**watch, "query": f"jwt={FIXED}"})
      and D({**watch, "path": f"{EDGE}/LOUNGE", "query": f"jwt={FIXED}"}))
check("HLS with ?access_token=<fixed token> -> watches",
      D({**watch, "protocol": "hls", "query": f"access_token={FIXED}"}))
check("set, live video WITHOUT a token is refused (ACCESS_TOKENS still optional)",
      settings.access_tokens == "optional" and not D({**watch, "query": ""}))
check("...another fixed-looking token is refused; a signed live token still opens",
      not D({**watch, "query": "jwt=ceravis-bench-live-guess"}) and D({**watch, "query": f"jwt={live}"}))
check("the fixed token opens live only: playback / PTZ / talk with it -> 401",
      allow(scope(bearer=FIXED)) == (401, ca.TOKEN_REFUSED)
      and allow(scope(bearer=FIXED), "ptz", camera="LIVING_ROOM") == (401, ca.TOKEN_REFUSED)
      and allow(scope(query=f"access_token={FIXED}"), "talk", camera="LIVING_ROOM", once=True)
      == (401, ca.TOKEN_REFUSED))
check("every other action keeps its rule (optional: no token, the old way)",
      allow(scope()) == "edge_id" and allow(scope(), "ptz", camera="LIVING_ROOM") == "edge_id")
check("a live snapshot (the same `live` action): fixed token in, no token 401",
      allow(scope(bearer=FIXED), "live", camera="LIVING_ROOM") == "static"
      and allow(scope(), "live", camera="LIVING_ROOM") == (401, ca.TOKEN_REQUIRED))
check("the device's own signed-in console still watches without it",
      allow(scope(cookie=console), "live", camera="LIVING_ROOM") == "session")
report = ca.access_report()
check("counted as 'static', and /system/health says a fixed token is set",
      report["fixed_live_token"] is True and report["since_start"]["live"].get("static", 0) >= 3,
      json.dumps(report))
settings.access_tokens = "off"
check("ACCESS_TOKENS=off switches it off too (no check at all, as before)",
      allow(scope(), "live", camera="LIVING_ROOM") == "edge_id" and sup._auth_lines() == [])
settings.access_tokens = "optional"


class Lines(logging.Handler):
    def __init__(self):
        super().__init__()
        self.lines = []

    def emit(self, record):
        self.lines.append(record.getMessage())


said = Lines()
ca.logger.addHandler(said)
ca._last_logged.clear()
before = ca.access_report()["since_start"]["live"]["refused"]
for _ in range(5):
    D({**watch, "query": "", "ip": "198.51.100.7"})
ca.logger.removeHandler(said)
check("a viewer without the token, retrying: every try counted, logged once a minute (with where from)",
      ca.access_report()["since_start"]["live"]["refused"] == before + 5 and len(said.lines) == 1
      and "no access token" in said.lines[0] and "198.51.100.7" in said.lines[0] and FIXED not in said.lines[0],
      str(said.lines))
try:
    Settings(access_live_token_sha256="not-a-sha256")
    bad_value = None
except ValidationError:
    bad_value = "refused"
check("a value that is not a SHA-256 stops the service at start (never a silent open door)",
      bad_value == "refused")
settings.access_live_token_sha256 = ""
check("unset (every device but a bench): live video without a token works the old way",
      D({**watch, "query": ""}) and ca.access_report()["fixed_live_token"] is False)

print()
if FAILURES:
    print(f"{len(FAILURES)} check(s) FAILED:")
    for f in FAILURES:
        print(f"  - {f}")
    sys.exit(1)
print("All access-token checks passed.")
