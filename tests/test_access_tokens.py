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
  3. the switch ACCESS_TOKENS (every action but live video): off = the edge_id
     alone as before; optional = a token when sent must be valid, none still
     works; required = no token, no action (the device's own signed-in console
     counts); the address check comes first; refusals say one fixed sentence;
     every way in is counted;
  4. live video: MediaMTX's hook — its own RTSP readers and API pass, outside
     publishing / playback never, HLS never (live is WebRTC only); a WebRTC
     viewer ALWAYS needs a live token, whatever ACCESS_TOKENS says; the
     console's own live token; the hook reachable from the device itself only;
     mediamtx.yml always asks the hook;
  5. the routes: PTZ and talk-back refuse a bad token with the right answer; PTZ takes a token
     always (3c): move and revert of its camera, reusable until exp, 1 min;
     the timeline, the snapshot, camera control and playback take one always
     (3d): ONE call per token, 1 min (playback's sessions:
     tests/test_playback_sessions.py);
  6. a refusal repeated within a minute is counted every time, logged once;
  7. the app server's stream token (two parts: base64url(payload) "." hex
     HMAC-SHA256(device key, part 1)): live video opens with it, by Bearer or
     link, its camera only; a changed payload, another key, a seal over the
     JSON instead of part 1, a short seal, another device, expired — refused;
  8. a token is good until its exp and never from that second on (no grace),
     for both forms; a live token starts ONE stream (MediaMTX's hook refuses
     it as used the second time); a one-time token's jti is forgotten once it
     has expired;
  9. the snapshot's answer is signed — Base64(HMAC-SHA256(device key,
     Base64(body + the token's iat))), checked by this test's own code —
     through FastAPI itself: every answer after the token was accepted (a 404
     too), never a refusal, never the console's; the timeline's and camera
     control's never (owner, 2026-12-07/08), their tokens still used once.
     The iat is the one INSIDE the request's token: an X-Ceravis-Timestamp
     header (another second, or with milliseconds) changes nothing, and the
     worked example given to the app server is pinned (owner, 2026-12-08).

    python tests/test_access_tokens.py
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import inspect
import json
import os
import secrets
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
    body = {"aud": ME, "act": "playback", "iat": now, "exp": now + 60, "sub": "carer-7"}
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
      and refused(lambda: ca.verify_token(talk, "talk", once=True)) == ca.REPEATED)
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
check("?access_token=<token> (a WebSocket, a recordings playlist)",
      ca.token_of(scope(query="edge_id=x&access_token=abc")) == "abc")
check("a Basic header is not a token; nothing sent = None",
      ca.token_of(scope(headers=[(b"authorization", b"Basic dTpw")])) is None
      and ca.token_of(scope()) is None)


# --------------------------------------------------------------------------
print("\n3. the switch")


def allow(s, action="status", edge=None, camera=None, once=False):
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
check("optional: a valid token -> in by token", allow(scope(bearer=token(act="status"))) == "token")
r = allow(scope(bearer=bad))
check("optional: a token that is SENT must be valid -> 401, one fixed sentence (no reason, "
      "no edge_id, no token echoed)",
      r == (401, ca.TOKEN_REFUSED) and EDGE not in str(r) and bad not in str(r), str(r))
check("the address is checked first: a valid token on a wrong edge_id is 409",
      allow(scope(bearer=token(act="status"), fleet=False), edge="someone-else") == (409, ca.EDGE_ID_MISMATCH))
settings.access_tokens = "required"
check("required: no token -> 401 'access token required'",
      allow(scope()) == (401, ca.TOKEN_REQUIRED))
check("required: a valid token -> in", allow(scope(bearer=token(act="status"))) == "token")
from api.auth import sessions                                         # noqa: E402
console = sessions.issue("care@example.com")
check("required: the device's own signed-in console needs no token (its session)",
      allow(scope(cookie=console)) == "session")
report = ca.access_report()
check("every way in is counted, per action, for /system/health",
      report["mode"] == "required"
      and {"token", "edge_id", "refused", "session"} <= set(report["since_start"]["status"]),
      json.dumps(report))

print("\n3b. talk-back: a token always, whatever the switch")
for switch in ("off", "optional", "required"):
    settings.access_tokens = switch
    talk_ok = token(act="talk", cam="LIVING_ROOM", exp=int(time.time()) + 60)
    check(f"{switch}: talk without a token -> 401 'access token required' (never the edge_id alone)",
          allow(scope(), "talk", camera="LIVING_ROOM") == (401, ca.TOKEN_REQUIRED))
    check(f"{switch}: talk with a bad token -> 401, one fixed sentence",
          allow(scope(bearer=bad), "talk", camera="LIVING_ROOM") == (401, ca.TOKEN_REFUSED))
    check(f"{switch}: talk with a valid talk token -> in by token",
          allow(scope(bearer=talk_ok), "talk", camera="LIVING_ROOM") == "token")
    check(f"{switch}: the device's own signed-in console still talks (its session)",
          allow(scope(cookie=console), "talk", camera="LIVING_ROOM") == "session")
settings.access_tokens = "off"
check("off: talk-SETUP keeps the switch (the edge_id alone), only talk is always",
      allow(scope(), "talk-setup") == "edge_id")
settings.access_tokens = "optional"
check("optional: talk-setup without a token still works the old way",
      allow(scope(), "talk-setup") == "edge_id")
check("a playback token does not open talk-back",
      allow(scope(bearer=token(exp=int(time.time()) + 60)), "talk") == (401, ca.TOKEN_REFUSED))
check("a talk token for another room does not open this one",
      allow(scope(bearer=token(act="talk", cam="LOUNGE", exp=int(time.time()) + 60)),
            "talk", camera="LIVING_ROOM") == (401, ca.TOKEN_REFUSED))
check("/system/health names the actions that take a token always",
      ca.access_report()["always"] == ["live", "control", "playback", "ptz", "snapshot", "talk", "timeline"],
      str(ca.access_report()["always"]))

print("\n3c. PTZ: a token always, whatever the switch")
for switch in ("off", "optional", "required"):
    settings.access_tokens = switch
    ptz_ok = token(act="ptz", cam="LIVING_ROOM", exp=int(time.time()) + 60)
    check(f"{switch}: PTZ without a token -> 401 'access token required' (never the edge_id alone)",
          allow(scope(), "ptz", camera="LIVING_ROOM") == (401, ca.TOKEN_REQUIRED))
    check(f"{switch}: PTZ with a valid ptz token -> in by token",
          allow(scope(bearer=ptz_ok), "ptz", camera="LIVING_ROOM") == "token")
    check(f"{switch}: the device's own signed-in console still moves cameras (its session)",
          allow(scope(cookie=console), "ptz", camera="LIVING_ROOM") == "session")
settings.access_tokens = "optional"
press = token(act="ptz", cam="LIVING_ROOM", exp=int(time.time()) + 60, jti="p-1")
check("one ptz token serves every press until its exp (not used up: move, move, revert)",
      [allow(scope(bearer=press), "ptz", camera="LIVING_ROOM") for _ in range(3)] == ["token"] * 3)
check("a ptz token for another camera does not move this one",
      allow(scope(bearer=token(act="ptz", cam="LOUNGE", exp=int(time.time()) + 60)),
            "ptz", camera="LIVING_ROOM") == (401, ca.TOKEN_REFUSED))
check("a live or playback token does not move a camera",
      allow(scope(bearer=token(act="live", cam="LIVING_ROOM", exp=int(time.time()) + 60)),
            "ptz", camera="LIVING_ROOM") == (401, ca.TOKEN_REFUSED)
      and allow(scope(bearer=token(exp=int(time.time()) + 60)), "ptz", camera="LIVING_ROOM")
      == (401, ca.TOKEN_REFUSED))
check("a ptz token over 1 minute is refused (1 minute exactly is fine)",
      allow(scope(bearer=token(act="ptz", cam="LIVING_ROOM", exp=int(time.time()) + 61,
                               iat=int(time.time()))), "ptz", camera="LIVING_ROOM") == (401, ca.TOKEN_REFUSED)
      and allow(scope(bearer=token(act="ptz", cam="LIVING_ROOM", exp=int(time.time()) + 60,
                                   iat=int(time.time()))), "ptz", camera="LIVING_ROOM") == "token")
from talkback.sessions import IDLE_CLOSE_SECS                       # noqa: E402
check("the owner's numbers (2026-12-07): ptz token 1 min (reusable), timeline / snapshot / control "
      "1 min (once), talk token 2 min (once), the room held 5 s after speech, an idle talk socket "
      "closed after 60 s",
      ca._LIFE_SECS_FOR == {"talk": 120, "ptz": 60, "timeline": 60, "snapshot": 60, "control": 60,
                           "playback": 60}
      and settings.talkback_floor_hold_secs == 5 and IDLE_CLOSE_SECS == 60,
      f"{ca._LIFE_SECS_FOR} hold={settings.talkback_floor_hold_secs} idle={IDLE_CLOSE_SECS}")

print("\n3d. timeline, snapshot, camera control, playback: a token always, ONE call per token, 1 minute")


def one(action, cam=None, life=60, **over):
    """A fresh one-call token for `action` (its own jti)."""
    now = int(time.time())
    return token(act=action, cam=cam, iat=now, exp=now + life, jti=secrets.token_hex(16), **over)


for action, cam in (("timeline", None), ("snapshot", "LIVING_ROOM"), ("control", "LIVING_ROOM"),
                    ("playback", "LIVING_ROOM")):
    for switch in ("off", "optional", "required"):
        settings.access_tokens = switch
        check(f"{switch}: {action} without a token -> 401 'access token required' (never the edge_id alone)",
              allow(scope(), action, camera=cam, once=True) == (401, ca.TOKEN_REQUIRED))
        check(f"{switch}: the device's own signed-in console still gets the {action} (its session)",
              allow(scope(cookie=console), action, camera=cam, once=True) == "session")
    settings.access_tokens = "optional"
    used = one(action, cam)
    check(f"{action}: a token opens ONE call; the same token again -> 401",
          allow(scope(bearer=used), action, camera=cam, once=True) == "token"
          and allow(scope(bearer=used), action, camera=cam, once=True) == (401, ca.TOKEN_REFUSED))
    check(f"{action}: a token over 1 minute is refused (1 minute exactly is fine)",
          allow(scope(bearer=one(action, cam, life=61)), action, camera=cam, once=True) == (401, ca.TOKEN_REFUSED)
          and allow(scope(bearer=one(action, cam)), action, camera=cam, once=True) == "token")
    check(f"{action}: a token without a jti is refused (it could not be used only once)",
          allow(scope(bearer=token(act=action, cam=cam, exp=int(time.time()) + 60)), action,
                camera=cam, once=True) == (401, ca.TOKEN_REFUSED))
check("a playback token opens no timeline, a live token no snapshot, a ptz token no camera control",
      allow(scope(bearer=one("playback")), "timeline", once=True) == (401, ca.TOKEN_REFUSED)
      and allow(scope(bearer=one("live", "LIVING_ROOM")), "snapshot", camera="LIVING_ROOM", once=True)
      == (401, ca.TOKEN_REFUSED)
      and allow(scope(bearer=one("ptz", "LIVING_ROOM")), "control", camera="LIVING_ROOM", once=True)
      == (401, ca.TOKEN_REFUSED))
check("a snapshot or control token for another camera does not open this one",
      allow(scope(bearer=one("snapshot", "LOUNGE")), "snapshot", camera="LIVING_ROOM", once=True)
      == (401, ca.TOKEN_REFUSED)
      and allow(scope(bearer=one("control", "LOUNGE")), "control", camera="LIVING_ROOM", once=True)
      == (401, ca.TOKEN_REFUSED))


# --------------------------------------------------------------------------
print("\n4. live video: MediaMTX's hook")
D = ca.media_decision


def live_token(**over) -> str:
    """A fresh live token: a live token starts ONE stream (its own jti)."""
    return token(act="live", cam="LIVING_ROOM", jti=secrets.token_hex(16), **over)


live = live_token()
check("this device's own RTSP readers and publishers pass (RTSP is loopback-only)",
      D({"action": "read", "protocol": "rtsp", "path": f"{EDGE}/LIVING_ROOM"})
      and D({"action": "publish", "protocol": "rtsp", "path": "LIVING_ROOM-aac"}))
check("its API / metrics pass; publishing or playback from outside never",
      D({"action": "api"}) and D({"action": "metrics"})
      and not D({"action": "publish", "protocol": "webrtc", "path": "x"})
      and not D({"action": "playback", "protocol": "hls", "path": "x"}))
check("WHEP with Authorization: Bearer (MediaMTX hands it over as jwt=) -> watches",
      D({"action": "read", "protocol": "webrtc", "path": f"{EDGE}/LIVING_ROOM", "query": f"jwt={live}"}))
check("...ONE stream start: the same token again is refused (owner, 2026-12-04)",
      not D({"action": "read", "protocol": "webrtc", "path": f"{EDGE}/LIVING_ROOM", "query": f"jwt={live}"})
      and refused(lambda: ca.verify_token(live, "live", "LIVING_ROOM", once=True)) == ca.REPEATED)
check("HLS never, not even with a fresh live token: live is WebRTC only (MediaMTX would ask about "
      "every HLS request, and a live token starts ONE stream)",
      not D({"action": "read", "protocol": "hls", "path": f"{EDGE}/LIVING_ROOM",
             "query": f"access_token={live_token()}"}))
other = live_token()
check("a live token for one camera does not open another — and that refusal does not use it up",
      not D({"action": "read", "protocol": "webrtc", "path": f"{EDGE}/KITCHEN", "query": f"jwt={other}"})
      and D({"action": "read", "protocol": "webrtc", "path": f"{EDGE}/LIVING_ROOM", "query": f"jwt={other}"}))
check("a live token without a jti starts nothing (it could not be used only once)",
      not D({"action": "read", "protocol": "webrtc", "path": f"{EDGE}/LIVING_ROOM",
             "query": f"jwt={token(act='live', cam='LIVING_ROOM')}"}))
check("a playback token does not open live video; a forged one never",
      not D({"action": "read", "protocol": "webrtc", "path": f"{EDGE}/LIVING_ROOM",
             "query": f"jwt={token()}"})
      and not D({"action": "read", "protocol": "webrtc", "path": f"{EDGE}/LIVING_ROOM",
                 "query": f"jwt={bad}"}))
no_token = []
for switch in ("off", "optional", "required"):
    settings.access_tokens = switch
    no_token.append(D({"action": "read", "protocol": "webrtc", "path": f"{EDGE}/LIVING_ROOM", "query": ""}))
settings.access_tokens = "optional"
check("no token, no live video — whatever ACCESS_TOKENS says (off, optional, required)",
      no_token == [False, False, False], str(no_token))
check("...while a live picture and the recording status follow ACCESS_TOKENS (optional: the old way)",
      allow(scope(), "live", camera="LIVING_ROOM") == "edge_id" and allow(scope()) == "edge_id")
own = ca.console_live_token(Request(scope(cookie=console, fleet=False)), {"camera": "LIVING_ROOM"})
check("the console's own live token (a minute, as Bearer) starts its camera ONCE and no other",
      own["expiresIn"] == 60
      and not D({"action": "read", "protocol": "webrtc", "path": f"{EDGE}/KITCHEN",
                 "query": f"jwt={own['token']}"})
      and D({"action": "read", "protocol": "webrtc", "path": f"{EDGE}/LIVING_ROOM",
             "query": f"jwt={own['token']}"})
      and not D({"action": "read", "protocol": "webrtc", "path": f"{EDGE}/LIVING_ROOM",
                 "query": f"jwt={own['token']}"}))
again = ca.console_live_token(Request(scope(cookie=console, fleet=False)), {"camera": "LIVING_ROOM"})
check("...and every ask gives a new token (its own jti), so every start has one",
      again["token"] != own["token"]
      and D({"action": "read", "protocol": "webrtc", "path": f"{EDGE}/LIVING_ROOM",
             "query": f"jwt={again['token']}"}))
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

# A bench's trusted laptop (LIVE_TRUSTED_MACS): the console's live token without
# a sign-in, only DIRECTLY on this device's own network and only for its MAC.
import ipaddress                                                     # noqa: E402
from api import auth as auth_mod                                     # noqa: E402
LAPTOP, OTHER = "02:00:00:00:00:01", "02:00:00:00:00:02"
_arp = {"10.42.0.66": LAPTOP, "10.42.0.10": OTHER}
_saved = (auth_mod._subnets, ca._neighbour_mac)
auth_mod._subnets = (time.monotonic() + 3600, [ipaddress.ip_network("10.42.0.0/24")])
ca._neighbour_mac = _arp.get


def laptop_token(client: str, *, fleet=False, xff=False):
    h = [(b"x-forwarded-for", b"10.42.0.66")] if xff else []
    try:
        return ca.console_live_token(Request(scope(client=client, fleet=fleet, headers=h)),
                                     {"camera": "LIVING_ROOM"})
    except HTTPException as exc:
        return exc.status_code


settings.live_trusted_macs = ""
check("no LIVE_TRUSTED_MACS (every device but the bench): a laptop on the hotspot gets no token",
      laptop_token("10.42.0.66") == 403)
settings.live_trusted_macs = " 02-00-00-00-00-01 "
got = laptop_token("10.42.0.66")
check("the listed laptop on the hotspot gets the console's minute token, named by its MAC, "
      "and it starts ONE stream",
      isinstance(got, dict) and got["expiresIn"] == 60
      and ca.token_facts(got["token"]).get("sub") == f"laptop {LAPTOP}"
      and D({"action": "read", "protocol": "webrtc", "path": f"{EDGE}/LIVING_ROOM",
             "query": f"jwt={got['token']}"})
      and not D({"action": "read", "protocol": "webrtc", "path": f"{EDGE}/LIVING_ROOM",
                 "query": f"jwt={got['token']}"}))
check("...another device on the same hotspot, the laptop's address through the tunnel, a proxied "
      "request naming it, an address off this device's networks: 403",
      laptop_token("10.42.0.10") == 403 and laptop_token("10.42.0.66", fleet=True) == 403
      and laptop_token("10.42.0.66", xff=True) == 403 and laptop_token("203.0.113.9") == 403)
check("the console's WHEP path is open at the gate (MediaMTX judges the token) and answers only "
      "this device's own network",
      gate("/api/v1/media/whep/x/LIVING_ROOM/whep", client="10.42.0.66") == 200
      and ca._WHEP_PATH.fullmatch("edge-1/LIVING_ROOM/whep") is not None
      and ca._WHEP_PATH.fullmatch("../v3/config/global/get") is None
      and ca._WHEP_PATH.fullmatch("edge-1/LIVING_ROOM/whep/x") is None)
try:
    asyncio.run(ca.console_whep("e/LIVING_ROOM/whep", Request(scope(client="10.42.0.66", fleet=True))))
    via_tunnel = None
except HTTPException as exc:
    via_tunnel = exc.status_code
check("...through the tunnel it is refused (403)", via_tunnel == 403, str(via_tunnel))
settings.live_trusted_macs = ""
auth_mod._subnets, ca._neighbour_mac = _saved

from livestream import mediamtx_supervisor as sup                    # noqa: E402
settings.access_tokens = "off"
lines = sup._auth_lines()
settings.access_tokens = "optional"
check("mediamtx.yml asks the hook about every viewer, also with ACCESS_TOKENS off; its API, "
      "metrics, pprof not",
      "authMethod: http" in lines and "authHTTPAddress: http://127.0.0.1:8000/api/v1/media/auth" in lines
      and {"- action: api", "- action: metrics", "- action: pprof"} <= set(lines), str(lines))


# --------------------------------------------------------------------------
print("\n5. the routes")
from api import camera_routes, recording_routes, talkback_routes   # noqa: E402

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
    def __init__(self):
        self.note = None

    def access(self, note):
        self.note = note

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
for switch in ("off", "optional"):
    settings.access_tokens = switch
    ws = FakeSocket({**scope(query=f"edge_id={EDGE}"), "type": "websocket"})
    asyncio.run(talkback_routes._talk(ws, FakeLog(), "LIVING_ROOM", None, "c1", "Carer", "u1", "h"))
    check(f"{switch}: a talk socket with NO token is refused 'token' (told one is needed), closed 4401",
          ws.sent and ws.sent[0]["code"] == "token" and "needs an access token" in ws.sent[0]["message"]
          and ws.closed and ws.closed[0] == talkback_routes.WS_UNAUTHORIZED, f"{ws.sent[:1]} {ws.closed}")
settings.access_tokens = "optional"

from talkback import audit                                          # noqa: E402
audit.PATH = _TMP / "talkback_log.jsonl"
secret_like = token(act="talk", jti="j-log", exp=int(time.time()) + 60)
entry = audit.Session("LIVING_ROOM", {"edge_id": EDGE, "access_token": secret_like, "client_id": "c1"},
                      holder="h", user_agent="", name="", user_id="", client_id="c1").entry
check("the talk log never keeps the access token, not even a part of it; the edge_id as its last 6 only",
      "access_token" not in entry["request"]["query"]
      and not any(part[-6:] in json.dumps(entry) for part in secret_like.split("."))
      and EDGE not in json.dumps(entry) and entry["request"]["query"]["edge_id"] == "…" + EDGE[-6:],
      json.dumps(entry["request"]["query"]))


# --------------------------------------------------------------------------
print("\n6. refusals: counted every time, logged once a minute")
import logging                                                       # noqa: E402


class Lines(logging.Handler):
    def __init__(self):
        super().__init__()
        self.lines = []

    def emit(self, record):
        self.lines.append(record.getMessage())


watch = {"action": "read", "protocol": "webrtc", "path": f"{EDGE}/LIVING_ROOM"}
said = Lines()
ca.logger.addHandler(said)
ca._last_logged.clear()
before = ca.access_report()["since_start"]["live"].get("refused", 0)
for _ in range(5):
    D({**watch, "query": "", "ip": "198.51.100.7"})
ca.logger.removeHandler(said)
check("a viewer without a token, retrying: every try counted, logged once a minute (with where from)",
      ca.access_report()["since_start"]["live"]["refused"] == before + 5 and len(said.lines) == 1
      and "no access token" in said.lines[0] and "198.51.100.7" in said.lines[0],
      str(said.lines))


# --------------------------------------------------------------------------
print("\n7. the app server's stream token (two parts)")


def stream(claims: dict | None = None, *, key: str = DEVICE_KEY, **over) -> str:
    """A stream token as the app server makes it (owner, 2026-12-04)."""
    now = int(time.time())
    body = {"aud": ME, "act": "live", "cam": "LIVING_ROOM", "iat": now, "exp": now + 60,
            "jti": secrets.token_hex(16), "sub": "u-5e4baf"}
    body.update(claims or {})
    body.update(over)
    part1 = b64(json.dumps(body, separators=(",", ":")).encode())
    return part1 + "." + hmac.new(key.encode(), part1.encode(), hashlib.sha256).hexdigest()


known = ("eyJhdWQiOiJjZXJhdmlzLWFjZzA4bWJ2MyIsImFjdCI6ImxpdmUiLCJjYW0iOiJMT1VOR0UiLCJpYXQiOjE3OTYyOTkyMDAs"
         "ImV4cCI6MTc5NjI5OTI2MCwianRpIjoiMjA2OTJjODQ0ZjY3ZWU0YWFiNzBmMmNhNjE5ZWI1NjIiLCJzdWIiOiJ1LTVmMmM5MSJ9")
check("the rule's known answer (dummy key): part 2 = hex HMAC-SHA256(device key as text, part 1)",
      hmac.new(DEVICE_KEY.encode(), known.encode(), hashlib.sha256).hexdigest()
      == "96f22d9dcff902f153441e1cb1e395390396c68810844704c45ad6362475e11f")
good = stream()
check("WHEP with Authorization: Bearer <stream token> (as jwt=) -> watches",
      D({"action": "read", "protocol": "webrtc", "path": f"{EDGE}/LIVING_ROOM", "query": f"jwt={good}"}))
check("...once: the same stream token again is refused",
      not D({"action": "read", "protocol": "webrtc", "path": f"{EDGE}/LIVING_ROOM", "query": f"jwt={good}"}))
check("...and with ?access_token=<stream token> on the link",
      D({"action": "read", "protocol": "webrtc", "path": f"{EDGE}/LIVING_ROOM",
         "query": f"access_token={stream()}"}))
check("...a seal in capitals is the same seal",
      ca.verify_token(good.split(".")[0] + "." + good.split(".")[1].upper(), "live", "LIVING_ROOM") is not None)
check("...its claims come back as they were sent",
      ca.verify_token(good, "live", "LIVING_ROOM")["sub"] == "u-5e4baf")
check("a stream token for one camera does not open another",
      not D({"action": "read", "protocol": "webrtc", "path": f"{EDGE}/KITCHEN", "query": f"jwt={good}"}))
talk_s = stream(act="talk")
check("talk-back takes the same two-part token (act talk): in the link once, then refused as used",
      allow(scope(query=f"access_token={talk_s}"), "talk", camera="LIVING_ROOM", once=True) == "token"
      and allow(scope(query=f"access_token={talk_s}"), "talk", camera="LIVING_ROOM", once=True)
      == (401, ca.TOKEN_REFUSED))
check("...and as Authorization: Bearer (a native app's socket)",
      allow(scope(bearer=stream(act="talk")), "talk", camera="LIVING_ROOM", once=True) == "token")
bare = b64(json.dumps({"aud": ME, "act": "ptz", "cam": "LIVING_ROOM", "iat": int(time.time()),
                       "exp": int(time.time()) + 60}, separators=(",", ":")).encode())
bare += "." + hmac.new(DEVICE_KEY.encode(), bare.encode(), hashlib.sha256).hexdigest()
check("PTZ takes the two-part token with only aud, act, cam, iat, exp (no jti, no sub): every press "
      "for its minute",
      [allow(scope(bearer=bare), "ptz", camera="LIVING_ROOM") for _ in range(3)] == ["token"] * 3)
check("...a two-part talk token over 2 minutes is refused",
      allow(scope(bearer=stream(act="talk", exp=int(time.time()) + 180)), "talk",
            camera="LIVING_ROOM", once=True) == (401, ca.TOKEN_REFUSED))
p1, seal = good.split(".")
json_seal = hmac.new(DEVICE_KEY.encode(), base64.urlsafe_b64decode(p1 + "=" * (-len(p1) % 4)),
                     hashlib.sha256).hexdigest()
stream_cases = {
    "a changed payload, the old seal": lambda: ca.verify_token(
        stream(cam="KITCHEN").split(".")[0] + "." + seal, "live", "KITCHEN"),
    "sealed with another key": lambda: ca.verify_token(stream(key="0" * 64), "live", "LIVING_ROOM"),
    "sealed with the device key hex-decoded": lambda: ca.verify_token(
        p1 + "." + hmac.new(bytes.fromhex(DEVICE_KEY), p1.encode(), hashlib.sha256).hexdigest(),
        "live", "LIVING_ROOM"),
    "sealed over the decoded JSON, not part 1": lambda: ca.verify_token(p1 + "." + json_seal, "live", "LIVING_ROOM"),
    "a seal that is not 64 hex characters": lambda: ca.verify_token(p1 + "." + seal[:-1], "live", "LIVING_ROOM"),
    "a seal in base64url instead of hex": lambda: ca.verify_token(
        p1 + "." + b64(bytes.fromhex(seal)), "live", "LIVING_ROOM"),
    "for another device": lambda: ca.verify_token(stream(aud="ceravis-someone-else"), "live", "LIVING_ROOM"),
    "for another action": lambda: ca.verify_token(stream(), "ptz", "LIVING_ROOM"),
    "expired over a minute ago": lambda: ca.verify_token(
        stream(iat=int(time.time()) - 300, exp=int(time.time()) - 120), "live", "LIVING_ROOM"),
    "an empty part": lambda: ca.verify_token(p1 + ".", "live", "LIVING_ROOM"),
}
for label, fn in stream_cases.items():
    why = refused(fn)
    check(f"refused: {label}", why is not None, why or "ACCEPTED")
KEY_FILE.unlink()
check("a device with no key refuses a stream token too",
      refused(lambda: ca.verify_token(good, "live", "LIVING_ROOM")) == ca._NO_KEY)
KEY_FILE.write_text(DEVICE_KEY, encoding="utf-8")
check("the three-part token still works beside it",
      ca.verify_token(token(act="live", cam="LIVING_ROOM"), "live", "LIVING_ROOM") is not None)


# --------------------------------------------------------------------------
print("\n7b. what a refused token said: the device's log and the talk log (owner, 2026-12-08)")
live_for_talk = stream(cam="LOUNGE")                      # the app's case: a LIVE token on the talk socket
facts = ca.token_facts(live_for_talk)
check("token_facts: what the token asks for — act, cam, sub — and nothing else (owner, 2026-12-08)",
      facts == {"act": "live", "cam": "LOUNGE", "sub": "u-5e4baf"}, json.dumps(facts))
check("...never any part of the token (no tail, no seal, no jti, no aud, no times)",
      not any(part[-6:] in json.dumps(facts) for part in live_for_talk.split("."))
      and not {"tail", "jti", "aud", "iat", "exp", "life_secs", "left_secs", "form"} & set(facts),
      json.dumps(facts))
check("...a JWT too; garbage is 'cannot be read'; no token, no facts",
      ca.token_facts(token(act="talk")) == {"act": "talk", "cam": None, "sub": "carer-7"}
      and ca.token_facts("not-a-token") == {"readable": False} and ca.token_facts("x.y") == {"readable": False}
      and ca.token_facts(None) is None)
said = Lines()
ca.logger.addHandler(said)
ca._last_logged.clear()
ws_scope = {**scope(query=f"access_token={live_for_talk}", headers=[(b"origin", b"https://app.example")]),
            "type": "websocket", "path": "/api/v1/talkback/LOUNGE/stream"}
ws, note_log = FakeSocket(ws_scope), FakeLog()
asyncio.run(talkback_routes._talk(ws, note_log, "LOUNGE", None, "c1", "Carer", "u1", "h"))
ca.logger.removeHandler(said)
line = said.lines[-1] if said.lines else ""
check("a live token on the talk socket: refused 'token', 4401, and the device's log line says why AND what "
      "the token said (act=live cam=LOUNGE), the call (WS path) and the caller's origin",
      ws.sent and ws.sent[0]["code"] == "token" and ws.closed[0] == 4401
      and "talk refused (WS /api/v1/talkback/LOUNGE/stream, origin https://app.example): not for talk" in line
      and line.endswith("— the token (link) says act=live cam=LOUNGE sub=u-5e4baf"), line)
check("...the line never carries the token (no part of it) or the edge_id",
      not any(part[-6:] in line for part in live_for_talk.split(".")) and EDGE not in line, line)
n = note_log.note or {}
check("...and the talk log gets it too (access): refused, why, in the link, the token's act and cam",
      n.get("how") == "refused" and n.get("why") == "not for talk" and n.get("in") == "link"
      and n["token"]["act"] == "live" and n["token"]["cam"] == "LOUNGE" and n.get("action") == "talk",
      json.dumps(n))
ok_talk, granted_log = stream(act="talk", cam="LOUNGE"), FakeLog()
ws = FakeSocket({**scope(bearer=ok_talk), "type": "websocket", "path": "/api/v1/talkback/LOUNGE/stream"})
asyncio.run(talkback_routes._talk(ws, granted_log, "LOUNGE", None, "c1", "Carer", "u1", "h"))
g = granted_log.note or {}
check("a talk token that is let in is written the same way (how token, in the header, act talk)",
      g.get("how") == "token" and g.get("in") == "header" and g["token"]["act"] == "talk", json.dumps(g))
ws, none_log = FakeSocket({**scope(), "type": "websocket"}), FakeLog()
asyncio.run(talkback_routes._talk(ws, none_log, "LOUNGE", None, "c1", "Carer", "u1", "h"))
check("no token: the talk log says so (refused, no access token, token none)",
      (none_log.note or {}).get("why") == "no access token" and none_log.note["token"] is None,
      json.dumps(none_log.note))
entry = audit.Session("LOUNGE", {}, holder="h", user_agent="", name="", user_id="", client_id="c1",
                      origin="https://app.example\x00\n").entry
check("the talk log keeps the caller's web origin (printable, bounded)",
      entry["request"]["origin"] == "https://app.example", entry["request"]["origin"])

# The two refusals by their plain names (owner, 2026-12-08), in the device's log and the talk log.
said = Lines()
ca.logger.addHandler(said)
ca._last_logged.clear()
once_t = stream(act="talk", cam="LOUNGE")
for _ in range(2):
    ws, again_log = FakeSocket({**scope(bearer=once_t), "type": "websocket",
                                "path": "/api/v1/talkback/LOUNGE/stream"}), FakeLog()
    asyncio.run(talkback_routes._talk(ws, again_log, "LOUNGE", None, "c1", "Carer", "u1", "h"))
T0 = int(time.time())
old_t = stream(act="talk", cam="LOUNGE", iat=T0 - 120, exp=T0 - 60)
ws, old_log = FakeSocket({**scope(bearer=old_t), "type": "websocket",
                          "path": "/api/v1/talkback/LOUNGE/stream"}), FakeLog()
asyncio.run(talkback_routes._talk(ws, old_log, "LOUNGE", None, "c1", "Carer", "u1", "h"))
ca.logger.removeHandler(said)
check("the same token again: 'repeat refused (this token was used already)' — the talk log and the log line",
      again_log.note["why"] == ca.REPEATED == "repeat refused (this token was used already)"
      and any(ca.REPEATED in x and "act=talk cam=LOUNGE sub=u-5e4baf" in x for x in said.lines),
      f"{again_log.note} {said.lines}")
check("a token past its exp: 'expired (past its exp)' — the talk log and the log line",
      old_log.note["why"] == ca.EXPIRED == "expired (past its exp)"
      and any(ca.EXPIRED in x for x in said.lines), f"{old_log.note} {said.lines}")

# uvicorn writes a call's link whole (its access line; a socket's accept line): the
# token is hidden there too. The filter is taken from main.py's own source (importing
# main would pull the whole AI stack in).
import ast                                                          # noqa: E402
import logging as _logging                                          # noqa: E402
import re                                                           # noqa: E402
_src = (ROOT / "edge" / "main.py").read_text(encoding="utf-8")
_nodes = [n for n in ast.parse(_src).body
          if (isinstance(n, (ast.ClassDef, ast.FunctionDef)) and n.name in ("_HideTokens", "_hidden"))
          or (isinstance(n, ast.Assign) and any(getattr(t, "id", "") == "_TOKEN_IN_LINK" for t in n.targets))]
_ns = {"re": re, "logging": _logging}
exec(compile(ast.Module(body=_nodes, type_ignores=[]), "main.py", "exec"), _ns)
hide = _ns["_HideTokens"]()
sock_rec = _logging.LogRecord("uvicorn.error", 20, "", 0, '%s - "WebSocket %s" [accepted]',
                              ("103.211.39.51:0", f"/{EDGE}/api/v1/talkback/LOUNGE/stream?access_token="
                                                  f"{once_t}&client_id=app-1&name=Caregiver"), None)
http_rec = _logging.LogRecord("uvicorn.access", 20, "", 0, '%s - "%s %s HTTP/%s" %d',
                              ("1.2.3.4:0", "GET", f"/api/v1/talkback?access_token={once_t}", "1.1", 401), None)
hide.filter(sock_rec)
hide.filter(http_rec)
check("uvicorn's socket line and access line: the token is '(hidden)', the rest of the line as it was",
      "access_token=(hidden)&client_id=app-1&name=Caregiver\" [accepted]" in sock_rec.getMessage()
      and http_rec.getMessage() == '1.2.3.4:0 - "GET /api/v1/talkback?access_token=(hidden) HTTP/1.1" 401'
      and not any(part[-6:] in sock_rec.getMessage() + http_rec.getMessage() for part in once_t.split(".")),
      sock_rec.getMessage()[-90:] + " | " + http_rec.getMessage())
check("...and the polling filter still reads its arguments (method, status) after it",
      http_rec.args[1] == "GET" and http_rec.args[4] == 401)


# --------------------------------------------------------------------------
print("\n8. a token is good until its exp, never from that second on; a live one starts ONE stream"
      " (owner, 2026-12-04)")
T = 1796362460                                   # 2026-12-04 11:04:20 IST: Java's sample iat
_real_now = ceravis_api._now


def at(when: float, fn):
    """fn() with this device's (server-corrected) clock pinned at `when`."""
    ceravis_api._now = lambda: when
    try:
        return fn()
    finally:
        ceravis_api._now = _real_now


settings.access_tokens = "optional"
live = stream(iat=T, exp=T + 60)
for when, label in ((T, "at iat"), (T + 59.999, "a millisecond before exp")):
    check(f"a 60 s stream token is accepted {label}",
          at(when, lambda: ca.verify_token(live, "live", "LIVING_ROOM")) is not None)
for when, label in ((T + 60, "at exp itself"), (T + 61, "one second after exp"),
                    (T + 119, "59 s after exp (accepted before 2026-12-04)")):
    check(f"...and refused as expired {label}",
          refused(lambda: at(when, lambda: ca.verify_token(live, "live", "LIVING_ROOM"))) == ca.EXPIRED)
hook = {"action": "read", "protocol": "webrtc", "path": "edge/LIVING_ROOM", "ip": "127.0.0.1",
        "query": f"jwt={live}"}
check("through MediaMTX's hook: starts a stream at exp - 1 s; the same token again a moment later "
      "is refused (used), and at exp (expired)",
      at(T + 59, lambda: ca.media_decision(hook)) is True
      and refused(lambda: at(T + 59.5, lambda: ca.verify_token(live, "live", "LIVING_ROOM", once=True)))
      == ca.REPEATED
      and at(T + 60, lambda: ca.media_decision(hook)) is False)
unused = stream(iat=T, exp=T + 60)
check("a token never used still ends at its exp: at exp it starts nothing",
      at(T + 60, lambda: ca.media_decision({**hook, "query": f"jwt={unused}"})) is False)
check("the three-part token follows the same exp rule",
      at(T + 59, lambda: ca.verify_token(token(act="live", iat=T, exp=T + 60), "live")) is not None
      and refused(lambda: at(T + 60, lambda: ca.verify_token(token(act="live", iat=T, exp=T + 60), "live")))
      == ca.EXPIRED)
check("a token issued up to a minute ahead of this clock is still taken (the issuer's clock ahead)",
      at(T, lambda: ca.verify_token(stream(iat=T + 30, exp=T + 90), "live", "LIVING_ROOM")) is not None
      and refused(lambda: at(T, lambda: ca.verify_token(stream(iat=T + 61, exp=T + 120), "live",
                                                         "LIVING_ROOM"))) is not None)
talk_t = token(act="talk", jti="j-exp", iat=T, exp=T + 90)
check("a one-time talk token: once before exp; at exp refused as expired, and its jti forgotten",
      at(T + 1, lambda: ca.verify_token(talk_t, "talk", once=True)) is not None
      and refused(lambda: at(T + 2, lambda: ca.verify_token(talk_t, "talk", once=True))) == ca.REPEATED
      and refused(lambda: at(T + 90, lambda: ca.verify_token(talk_t, "talk", once=True))) == ca.EXPIRED
      and at(T + 90, lambda: ca.verify_token(token(act="talk", jti="j-next", iat=T + 80, exp=T + 150),
                                            "talk", once=True)) is not None
      and "j-exp" not in ca._used)


# --------------------------------------------------------------------------
print("\n9. the signed answer: the snapshot — not the timeline, not camera control (owner, 2026-12-07/08)")
import types                                                         # noqa: E402
from datetime import timedelta                                       # noqa: E402

from fastapi import FastAPI                                          # noqa: E402

from common import clock                                              # noqa: E402
from recording.snapshot import SnapshotError                         # noqa: E402


def rule(body: bytes, iat: int, key: str = DEVICE_KEY) -> str:
    """The written rule, by this test's own code: Base64( HMAC-SHA256( device
    key as its text, Base64( body + iat ) ) )."""
    message = base64.b64encode(body + str(iat).encode("ascii"))
    return base64.b64encode(hmac.new(key.encode(), message, hashlib.sha256).digest()).decode()


IAT = 1796641200                                  # 2026-12-07 16:30:00 IST: the doc's samples
CONTROL_BODY = b'{"status":"restarted","action":"restart","camera_id":"LOUNGE","cameraLabel":"LOUNGE"}'
SNAPSHOT_BODY = (b'{"cameraId":"LOUNGE","label":"LOUNGE","source":"recording","timestamp":"2026-12-07T08:28:00+05:30",'
                 b'"requestedTimestamp":"2026-12-07T08:28:00+05:30","deltaMs":0,"format":"jpeg","width":2560,'
                 b'"height":1440,"bytes":187752,"image":"data:image/jpeg;base64,/9j/4AAQSkZJRgABAQ"}')
check("the rule's known answer (dummy key, iat 1796641200) — the edge signs the same",
      rule(SNAPSHOT_BODY, IAT) == "HP3J7LokkY4WGhqkEXfJzugRDUqtOUxhZmDH4qvLCf4="
      and ca.reply_signature(SNAPSHOT_BODY, IAT) == rule(SNAPSHOT_BODY, IAT))

# The routes' own surroundings, stood in for: one camera (LOUNGE) with one
# stretch of footage, a live frame, a camera that restarts.
LOUNGE = types.SimpleNamespace(camera_id="LOUNGE", camera_name="LOUNGE")


def resolve(camera):
    if ca.canon(camera) != "LOUNGE":
        raise HTTPException(404, f"no camera for '{camera}'")
    return LOUNGE


recording_routes._resolve_camera = resolve
recording_routes.CameraConfig = lambda: types.SimpleNamespace(get_all=lambda: [LOUNGE])
_end = clock.now() - timedelta(minutes=5)
recording_routes.recording_index.ranges = lambda path: [(_end - timedelta(seconds=53.8), _end)]
FRAME = b"\xff\xd8 a jpeg \xff\xd9"
recording_routes.recording_snapshot.live_snapshot = lambda *a, **k: types.SimpleNamespace(
    time=clock.now(), source="buffer", jpeg=FRAME, width=2, height=2)


def no_footage(*a, **k):
    raise SnapshotError("no footage recorded at that instant")


recording_routes.recording_snapshot.archive_snapshot = no_footage
camera_routes._camera_by_label = lambda label: LOUNGE if ca.canon(label) == "LOUNGE" else None
camera_routes._apply_camera_action = lambda request, cam, action: action != "stop"

app = FastAPI()
app.include_router(recording_routes.router)
app.include_router(camera_routes.router)


def call(method: str, path: str, *, bearer: str | None = None, cookie: str | None = None,
         query: str = "", body: dict | None = None, headers: dict | None = None) -> dict:
    """One request through FastAPI itself (routing, parameters, its exception
    handling): status, headers, body bytes."""
    raw = json.dumps(body).encode() if body is not None else b""
    sent = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    if body is not None:
        sent.append((b"content-type", b"application/json"))
    s = scope(bearer=bearer, cookie=cookie, query=query, headers=sent)
    s.update({"method": method, "path": path, "raw_path": path.encode(), "root_path": "",
              "scheme": "http", "server": ("edge", 80), "asgi": {"version": "3.0"}, "http_version": "1.1"})
    out = {"body": b"", "headers": {}}
    given = []

    async def receive():
        if given:
            return {"type": "http.disconnect"}
        given.append(1)
        return {"type": "http.request", "body": raw, "more_body": False}

    async def send(m):
        if m["type"] == "http.response.start":
            out["status"] = m["status"]
            out["headers"] = {k.decode().lower(): v.decode() for k, v in m["headers"]}
        elif m["type"] == "http.response.body":
            out["body"] += m.get("body", b"")

    asyncio.run(app(s, receive, send))
    return out


def iat_of(tok: str) -> int:
    payload = tok.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))["iat"]


def signed_by_rule(r: dict, tok: str) -> bool:
    return r["headers"].get("x-ceravis-signature") == rule(r["body"], iat_of(tok))


SIG = "x-ceravis-signature"
settings.access_tokens = "optional"
tl = one("timeline")
r = call("GET", "/api/v1/recordings/timeline", bearer=tl)
check("timeline with a token: 200, the answer as before, NOT signed (owner, 2026-12-07)",
      r["status"] == 200 and json.loads(r["body"])["camera_count"] == 1 and SIG not in r["headers"],
      f"{r['status']} {r['headers'].get(SIG)}")
r2 = call("GET", "/api/v1/recordings/timeline", bearer=tl)
check("...the same token again: 401 'access token not valid', unsigned",
      r2["status"] == 401 and json.loads(r2["body"]) == {"detail": ca.TOKEN_REFUSED} and SIG not in r2["headers"])
r = call("GET", "/api/v1/recordings/timeline")
check("...no token: 401 'access token required', unsigned (whatever ACCESS_TOKENS says)",
      r["status"] == 401 and json.loads(r["body"]) == {"detail": ca.TOKEN_REQUIRED} and SIG not in r["headers"])
r = call("GET", "/api/v1/recordings/timeline", cookie=console)
check("...the device's own signed-in console: 200, the same answer",
      r["status"] == 200 and json.loads(r["body"])["camera_count"] == 1 and SIG not in r["headers"])
one_cam = one("timeline", "LOUNGE")
r = call("GET", "/api/v1/recordings/LOUNGE/timeline", bearer=one_cam)
check("one camera's timeline: 200, not signed; its token opens ONE call",
      r["status"] == 200 and json.loads(r["body"])["camera_id"] == "LOUNGE" and SIG not in r["headers"]
      and call("GET", "/api/v1/recordings/LOUNGE/timeline", bearer=one_cam)["status"] == 401)
r = call("GET", "/api/v1/recordings/KITCHEN/timeline", bearer=one("timeline", "KITCHEN"))
check("...an unknown camera: 404, as before, not signed",
      r["status"] == 404 and json.loads(r["body"]) == {"detail": "no camera for 'KITCHEN'"}
      and SIG not in r["headers"])

snap = one("snapshot", "LOUNGE")
r = call("GET", "/api/v1/recordings/LOUNGE/snapshot", bearer=snap, query="quality=50")
check("snapshot now, JSON: 200, the picture inline, signed by the rule",
      r["status"] == 200 and json.loads(r["body"])["image"].startswith("data:image/jpeg;base64,")
      and r["headers"].get("cache-control") == "no-store" and signed_by_rule(r, snap))
snap = one("snapshot", "LOUNGE")
r = call("GET", "/api/v1/recordings/LOUNGE/snapshot", bearer=snap, query="format=jpeg")
check("snapshot now, format=jpeg: the JPEG bytes as sent, signed by the rule (its X-Snapshot-* kept)",
      r["status"] == 200 and r["body"] == FRAME and r["headers"].get("x-snapshot-source") == "buffer"
      and signed_by_rule(r, snap))
snap = one("snapshot", "LOUNGE")
r = call("GET", "/api/v1/recordings/LOUNGE/snapshot", bearer=snap, query="ts=2026-01-01T00:00:00%2B05:30")
check("snapshot of an instant with no footage: 404, signed",
      r["status"] == 404 and json.loads(r["body"]) == {"detail": "no footage recorded at that instant"}
      and signed_by_rule(r, snap))
r = call("GET", "/api/v1/recordings/LOUNGE/snapshot", bearer=one("snapshot", "LIVING_ROOM"))
check("a snapshot token for another camera: 401, unsigned",
      r["status"] == 401 and SIG not in r["headers"])

# The app server's question (2026-12-08): which "ts" is appended? The iat INSIDE
# the request's token, nothing else (owner). An app server's token is often made
# a few seconds before the call; an X-Ceravis-Timestamp it sends (the call's own
# second, or with milliseconds) is not read.
PAST = "ts=2026-01-01T00:00:00%2B05:30"
NO_FOOTAGE = b'{"detail":"no footage recorded at that instant"}'
for query in ("", PAST):
    for stamp in (None, "{now:.0f}", "{now:.3f}"):
        made = int(time.time()) - 7
        tok = token(act="snapshot", cam="LOUNGE", iat=made, exp=made + 60, jti=secrets.token_hex(16))
        sent = {"X-Ceravis-Timestamp": stamp.format(now=time.time())} if stamp else {}
        r = call("GET", "/api/v1/recordings/LOUNGE/snapshot", bearer=tok, query=query, headers=sent)
        check(f"{'a past instant (404)' if query else 'now (200)'}, X-Ceravis-Timestamp "
              f"{sent.get('X-Ceravis-Timestamp', 'absent')}: signed over the TOKEN's iat only",
              r["status"] == (404 if query else 200) and signed_by_rule(r, tok)
              and all(r["headers"][SIG] != rule(r["body"], v) for v in sent.values()))

# The worked example for the app server (docs, 6.2): the DUMMY key, a snapshot
# token made at 1796641200, an instant with no footage — every value fixed.
ex = stream(act="snapshot", cam="LOUNGE", iat=IAT, exp=IAT + 60, jti="0f1e2d3c4b5a69788796a5b4c3d2e1f0")
r = at(IAT + 1, lambda: call("GET", "/api/v1/recordings/LOUNGE/snapshot", bearer=ex, query=PAST,
                             headers={"X-Ceravis-Timestamp": f"{IAT + 1}.250"}))
check("the worked example (dummy key, iat 1796641200, the 48-byte 'no footage' body): "
      "message eyJkZXRh…MTc5NjY0MTIwMA==, signature 7DLFIbIr…Q+j6tM=",
      r["status"] == 404 and r["body"] == NO_FOOTAGE
      and base64.b64encode(NO_FOOTAGE + b"1796641200").decode()
      == "eyJkZXRhaWwiOiJubyBmb290YWdlIHJlY29yZGVkIGF0IHRoYXQgaW5zdGFudCJ9MTc5NjY0MTIwMA=="
      and r["headers"].get(SIG) == "7DLFIbIrU+VEt/KOhZjdiylLZfHMfwBW3SAuOQ+j6tM=" == rule(NO_FOOTAGE, IAT),
      f"{r['status']} {r['headers'].get(SIG)}")

ctl = one("control", "LOUNGE")
r = call("POST", "/api/v1/cameras/control", bearer=ctl, body={"cameraLabel": "LOUNGE", "action": "restart"})
check("camera control: 200, the answer as before, NOT signed (owner, 2026-12-08)",
      r["status"] == 200 and r["body"] == CONTROL_BODY and SIG not in r["headers"], r["body"][:90].decode())
r = call("POST", "/api/v1/cameras/control", bearer=ctl, body={"cameraLabel": "LOUNGE", "action": "restart"})
check("...the same token again: 401, nothing restarted",
      r["status"] == 401 and json.loads(r["body"]) == {"detail": ca.TOKEN_REFUSED})
r = call("POST", "/api/v1/cameras/control", bearer=one("control", "LOUNGE"),
         body={"cameraLabel": "LOUNGE", "action": "stop"})
check("...a stop that failed: 409, as before, not signed",
      r["status"] == 409 and json.loads(r["body"]) == {"detail": "camera stop failed for LOUNGE"}
      and SIG not in r["headers"])
r = call("POST", "/api/v1/cameras/control", cookie=console, body={"cameraLabel": "LOUNGE", "action": "restart"})
check("...the device's own console: 200, no token needed",
      r["status"] == 200 and r["body"] == CONTROL_BODY and SIG not in r["headers"])

check("a signature belongs to its token's iat: the same body under another iat does not check",
      rule(SNAPSHOT_BODY, IAT) != rule(SNAPSHOT_BODY, IAT + 1))
params = inspect.signature(recording_routes.recording_snapshot_endpoint).parameters
check("FastAPI reads the signed route's own parameters, types resolved (an older FastAPI too)",
      params["quality"].annotation is int and params["request"].annotation is Request)

print()
if FAILURES:
    print(f"{len(FAILURES)} check(s) FAILED:")
    for f in FAILURES:
        print(f"  - {f}")
    sys.exit(1)
print("All access-token checks passed.")
