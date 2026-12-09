#!/usr/bin/env python3
"""
3A — recorded-video playback sessions (recording/playback_sessions, the
recordings routes), through FastAPI itself, over real files on disk.

Tokens here are built by THIS test from the written rule (JWT, HS256, key =
HMAC-SHA256(device key, "ceravis-access-v1")), not by the edge's own code.

  1. opening: no ticket, a bad one, one for another camera or action -> 401,
     whatever ACCESS_TOKENS says; a good ticket -> a one-line pointer playlist
     (BANDWIDTH, a relative session link with a 43-character key, no edge_id,
     no ticket); the same ticket again -> 401; the device's own signed-in
     console opens one without a ticket;
  2. the session: its playlist (relative segment links with nothing added, an
     ETag and 304) and its pieces open with the key alone; another camera, a
     made-up key, a malformed key -> one 401 sentence; a bad piece name -> 404;
  3. its end: 5 minutes unused, 4 hours at most, the service stopping, too
     many open (the longest unused closes) -> 401 from then on;
  4. the record: logs/playback.jsonl gets one "played" line per playback (who,
     camera, pieces, bytes, why it ended) and one "refused" line per refused
     opening; the key is in no log (the playback log, incoming.jsonl,
     uvicorn's lines);
  5. the old ways are gone: /{camera}/segment/{file} by edge_id is no route;
     the recording status list keeps ACCESS_TOKENS (its own action).

    python tests/test_playback_sessions.py
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import sys
import tempfile
import time
import types
from datetime import timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "edge"))
_TMP = Path(tempfile.mkdtemp(prefix="ceravis-playback-"))
os.environ["DATA_DIR"] = str(_TMP)

from fastapi import FastAPI                                         # noqa: E402

from api import control_auth as ca                                  # noqa: E402
from common import clock                                            # noqa: E402
from common.device_identity import identity                         # noqa: E402
from common.logbook import log_dir                                  # noqa: E402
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
settings.data_dir = str(_TMP)
(_TMP / ceravis_api.EDGE_KEY_FILE).write_text(DEVICE_KEY, encoding="utf-8")
REC = _TMP / "recordings"
settings.record_dir = str(REC)
settings.record_segment_secs = 5
settings.record_retention_hours = 12


def b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def ticket(act="playback", cam="LIVING_ROOM", life=60, **over) -> str:
    now = int(time.time())
    body = {"aud": ME, "act": act, "cam": cam, "iat": now, "exp": now + life,
            "jti": secrets.token_hex(16), "sub": "carer-7"}
    body.update(over)
    head = b64(json.dumps({"alg": "HS256", "typ": "JWT"}).encode())
    pay = b64(json.dumps(body).encode())
    k = hmac.new(DEVICE_KEY.encode(), b"ceravis-access-v1", hashlib.sha256).digest()
    return f"{head}.{pay}.{b64(hmac.new(k, f'{head}.{pay}'.encode(), hashlib.sha256).digest())}"


# ---- two cameras with real recorded pieces ---------------------------------
def record(path: str, count: int = 3, size: int = 50_000) -> list[str]:
    folder = REC / path
    folder.mkdir(parents=True, exist_ok=True)
    start = clock.now().replace(tzinfo=None) - timedelta(minutes=10)
    names = []
    for i in range(count):
        at = start + timedelta(seconds=5 * i)
        f = folder / (at.strftime("%Y-%m-%d_%H-%M-%S-%f") + ".ts")
        f.write_bytes(b"\x47" * size)
        done = at.timestamp() + 5
        os.utime(f, (done, done))
        names.append(f.name)
    return names


LIVING = record("LIVING_ROOM")
LOUNGE = record("LOUNGE")

from api import recording_routes                                    # noqa: E402
from recording import playback_sessions as ps                       # noqa: E402

CAMS = {"LIVING_ROOM", "LOUNGE"}


def resolve(camera):
    if camera not in CAMS:
        raise ca.HTTPException(404, f"no camera for '{camera}'")
    return types.SimpleNamespace(camera_id=camera)


recording_routes._resolve_camera = resolve
recording_routes.record_path_name = lambda cam: cam.camera_id

app = FastAPI()
app.include_router(recording_routes.router)


def call(path: str, *, bearer: str | None = None, cookie: str | None = None,
         query: str = "", headers: dict | None = None) -> dict:
    h = [(k.lower().encode(), v.encode()) for k, v in (headers or {}).items()]
    if bearer:
        h.append((b"authorization", f"Bearer {bearer}".encode()))
    if cookie:
        h.append((b"cookie", f"ceravis_session={cookie}".encode()))
    s = {"type": "http", "method": "GET", "path": path, "raw_path": path.encode(),
         "root_path": "", "scheme": "http", "server": ("edge", 80), "headers": h,
         "query_string": query.encode(), "client": ("203.0.113.9", 1),
         "asgi": {"version": "3.0"}, "http_version": "1.1", ca.FLEET_EDGE_KEY: EDGE}
    out = {"body": b"", "headers": {}}

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(m):
        if m["type"] == "http.response.start":
            out["status"] = m["status"]
            out["headers"] = {k.decode().lower(): v.decode() for k, v in m["headers"]}
        elif m["type"] == "http.response.body":
            out["body"] += m.get("body", b"")

    asyncio.run(app(s, receive, send))
    return out


BASE = "/api/v1/recordings"


def open_with(tok: str, camera: str = "LIVING_ROOM", how: str = "link") -> dict:
    if how == "link":
        return call(f"{BASE}/{camera}/playback.m3u8", query=f"edge_id={EDGE}&access_token={tok}")
    return call(f"{BASE}/{camera}/playback.m3u8", bearer=tok)


def key_of(r: dict) -> str | None:
    m = re.search(r"^session/([^/\s]+)/playback\.m3u8$", r["body"].decode(errors="replace"), re.M)
    return m.group(1) if m else None


def playback_log() -> list[dict]:
    f = log_dir(settings.data_path) / ps.LOG_NAME
    return [json.loads(x) for x in f.read_text(encoding="utf-8").splitlines()] if f.exists() else []


# --------------------------------------------------------------------------
print("\n1. opening a playback")
for switch in ("off", "optional", "required"):
    settings.access_tokens = switch
    r = call(f"{BASE}/LIVING_ROOM/playback.m3u8", query=f"edge_id={EDGE}")
    check(f"{switch}: the edge_id alone opens nothing -> 401 'access token required'",
          r["status"] == 401 and ca.TOKEN_REQUIRED in r["body"].decode(), str(r["status"]))
settings.access_tokens = "optional"
check("a forged ticket, a ticket for another camera, a live or timeline ticket -> 401",
      open_with(ticket() + "x")["status"] == 401
      and open_with(ticket(cam="LOUNGE"))["status"] == 401
      and open_with(ticket(act="live"))["status"] == 401
      and open_with(ticket(act="timeline", cam=None))["status"] == 401)
check("a ticket over 1 minute -> 401", open_with(ticket(life=61))["status"] == 401)
tok = ticket()
r = open_with(tok)
body = r["body"].decode()
KEY = key_of(r)
check("a good ticket -> 200, an HLS pointer playlist: #EXTM3U, the peak BANDWIDTH, ONE relative "
      "session link",
      r["status"] == 200 and body.startswith("#EXTM3U\n")
      and re.search(r"#EXT-X-STREAM-INF:BANDWIDTH=\d+\n", body) is not None
      and KEY is not None and r["headers"].get("cache-control") == "no-store"
      and "mpegurl" in r["headers"].get("content-type", ""), body)
bw = int(re.search(r"BANDWIDTH=(\d+)", body).group(1))
check("BANDWIDTH = the stored pieces' bits per second (50 000 bytes in 5 s = 80 000)",
      bw == 80_000, str(bw))
check("the key: 43 URL-safe characters (32 random bytes)",
      bool(KEY and re.fullmatch(r"[A-Za-z0-9_-]{43}", KEY)), str(len(KEY or "")))
check("the pointer carries no edge_id and no ticket",
      EDGE not in body and tok not in body and "access_token" not in body)
check("the same ticket again -> 401 (used once)", open_with(tok)["status"] == 401)
check("a ticket as Bearer opens one too", key_of(open_with(ticket(), how="bearer")) is not None)
check("the wrong edge_id with a good ticket -> 409 (the address is checked first)",
      call(f"{BASE}/LIVING_ROOM/playback.m3u8", query=f"edge_id=someone-else&access_token={ticket()}")
      ["status"] == 409)
from api.auth import sessions as ui_sessions                        # noqa: E402
console = ui_sessions.issue("care@example.com")
rc = call(f"{BASE}/LIVING_ROOM/playback.m3u8", cookie=console)
check("the device's own signed-in console opens one without a ticket", key_of(rc) is not None)
(REC / "EMPTY").mkdir()
CAMS.add("EMPTY")
n0 = ps.sessions.open_count()
check("a camera with no footage -> 404, and no session opened",
      open_with(ticket(cam="EMPTY"), "EMPTY")["status"] == 404 and ps.sessions.open_count() == n0)


# --------------------------------------------------------------------------
print("\n2. the session")
S = f"{BASE}/LIVING_ROOM/session/{KEY}"
r = call(f"{S}/playback.m3u8")
pl = r["body"].decode()
check("its playlist opens with the key alone: 200, the stored pieces, no ENDLIST",
      r["status"] == 200 and all(n in pl for n in LIVING) and "#EXT-X-ENDLIST" not in pl, str(r["status"]))
links = [ln for ln in pl.splitlines() if ln and not ln.startswith("#")]
check("every piece link is relative, 'segment/<file>', with nothing added (no ?, no edge_id, no token)",
      links == [f"segment/{n}" for n in LIVING], str(links[:2]))
etag = r["headers"].get("etag")
r2 = call(f"{S}/playback.m3u8", headers={"If-None-Match": etag})
check("a re-read that finds nothing new -> 304, no body", r2["status"] == 304 and r2["body"] == b"")
r = call(f"{S}/segment/{LIVING[0]}")
check("a piece opens with the key: 200, the file as recorded, private cache",
      r["status"] == 200 and len(r["body"]) == 50_000
      and r["headers"].get("content-type") == "video/mp2t"
      and r["headers"].get("cache-control", "").startswith("private"), str(r["status"]))
call(f"{S}/segment/{LIVING[1]}")
refusals = [
    call(f"{BASE}/LOUNGE/session/{KEY}/playback.m3u8"),            # another camera
    call(f"{BASE}/LOUNGE/session/{KEY}/segment/{LOUNGE[0]}"),
    call(f"{BASE}/LIVING_ROOM/session/{secrets.token_urlsafe(32)}/playback.m3u8"),   # made up
    call(f"{BASE}/LIVING_ROOM/session/short/playback.m3u8"),       # malformed
    call(f"{BASE}/NOWHERE/session/{KEY}/playback.m3u8"),           # unknown camera
]
check("another camera, a made-up key, a malformed key, an unknown camera -> one 401 sentence",
      [x["status"] for x in refusals] == [401] * 5
      and len({x["body"] for x in refusals}) == 1
      and recording_routes.PLAYBACK_CLOSED.encode() in refusals[0]["body"],
      str([x["status"] for x in refusals]))
check("the key still works for its own camera after those",
      call(f"{S}/playback.m3u8")["status"] == 200)
check("a bad piece name -> 404, nothing outside the recordings",
      call(f"{S}/segment/..%2F..%2Fedge_api.key")["status"] == 404
      and call(f"{S}/segment/not-a-piece.ts")["status"] == 404)


# --------------------------------------------------------------------------
print("\n3. its end")
sess = ps.sessions._open[KEY]
sess.last -= ps.IDLE_SECS
check("5 minutes unused -> 401 from then on", call(f"{S}/playback.m3u8")["status"] == 401
      and KEY not in ps.sessions._open)
k2 = key_of(open_with(ticket()))
ps.sessions._open[k2].opened -= ps.MAX_SECS
check("4 hours after it opened -> 401, even while in use",
      call(f"{BASE}/LIVING_ROOM/session/{k2}/segment/{LIVING[0]}")["status"] == 401)
k4 = key_of(open_with(ticket()))
ps.sessions.stop("the CERAVIS app stopped")
check("the service stopping ends every session -> 401",
      call(f"{BASE}/LIVING_ROOM/session/{k4}/playback.m3u8")["status"] == 401
      and ps.sessions.open_count() == 0)
keys = [key_of(open_with(ticket())) for _ in range(ps.MAX_OPEN)]
for k in keys[1:]:
    call(f"{BASE}/LIVING_ROOM/session/{k}/playback.m3u8")         # all used but the first
extra = key_of(open_with(ticket()))
check(f"more than {ps.MAX_OPEN} open: the longest unused closes, the rest stay",
      ps.sessions.open_count() == ps.MAX_OPEN and keys[0] not in ps.sessions._open
      and extra in ps.sessions._open and keys[1] in ps.sessions._open)
ps.sessions.stop()


# --------------------------------------------------------------------------
print("\n4. the record")
log = playback_log()
played = [x for x in log if x.get("event") == "played"]
first = played[0] if played else {}
check("one 'played' line per playback: who, which camera, pieces, bytes, how it ended",
      first.get("viewer") == "carer-7" and first.get("camera") == "LIVING_ROOM"
      and first.get("via") == "token" and first.get("pieces") == 2 and first.get("sent_mb") == 0.1
      and first.get("ended") == "unused for 5 minutes", json.dumps(first))
check("the 4-hour end, the stop and the crowding-out are written too",
      {"its 4-hour limit", "the CERAVIS app stopped"} <= {x["ended"] for x in played}
      and any(x["ended"].startswith("too many playbacks open") for x in played))
check("the console's playback is written as 'console'",
      any(x.get("viewer") == "console" and x.get("via") == "session" for x in played))
refused_lines = [x for x in log if x.get("event") == "refused"]
check("a refused opening is written at once ('refused', the reason)",
      len(refused_lines) >= 5 and all(x.get("reason") for x in refused_lines), str(len(refused_lines)))
req_ok = lambda x: isinstance(x.get("request"), dict) and isinstance(x.get("response"), dict)
op_ref = [x for x in refused_lines if x.get("stage") == "opening"]
check("a refused opening carries its request (method, path, how the ticket came, what it says) "
      "and the answer (401 + body)",
      bool(op_ref) and all(req_ok(x) and x["request"]["method"] == "GET"
                           and x["request"]["path"].endswith("/playback.m3u8")
                           and x["response"]["status"] == 401 for x in op_ref)
      and any(x["request"].get("ticket_in") == "?access_token=" and (x["request"].get("ticket_says") or {})
              .get("act") for x in op_ref)
      and any(x["request"].get("ticket_in") == "none sent" for x in op_ref),
      json.dumps(op_ref[:1]))
sess_ref = [x for x in refused_lines if x.get("stage") == "session"]
check("a refused session address is written too (stage 'session'), its path with the key hidden",
      bool(sess_ref) and all(req_ok(x) and "/session/(hidden)/" in x["request"]["path"]
                             and x["response"]["status"] == 401 for x in sess_ref), json.dumps(sess_ref[:1]))
failed = [x for x in log if x.get("event") == "failed"]
check("an opening that fails after the ticket (no footage, 404) is 'failed', names the viewer, "
      "with its answer",
      any(x.get("viewer") == "carer-7" and x["response"]["status"] == 404
          and "no footage" in x["reason"] for x in failed), json.dumps(failed[:1]))
check("a 'played' line carries the opening's request and answer, the playlist reads and missing pieces",
      req_ok(first) and first["response"]["status"] == 200 and "(key hidden)" in first["response"]["body"]
      and first.get("reads", 0) >= 1 and "missing" in first, json.dumps(first))
raw = (log_dir(settings.data_path) / ps.LOG_NAME).read_text(encoding="utf-8")
all_keys = [KEY, k2, k4, extra] + keys
check("no session key and no ticket is in the playback log",
      not any(k and k in raw for k in all_keys) and tok not in raw)

check("hide_key: a path or a log line keeps everything but the key",
      ps.hide_key(f"GET {S}/segment/{LIVING[0]} HTTP/1.1")
      == f"GET {BASE}/LIVING_ROOM/session/(hidden)/segment/{LIVING[0]} HTTP/1.1"
      and ps.hide_key("/api/v1/recordings/status") == "/api/v1/recordings/status")
from monitoring.request_log import requests as request_log          # noqa: E402
request_log.record("GET", f"{S}/playback.m3u8", 401, 1.0, "fleet", "203.0.113.9", [])
request_log.record("GET", f"{S}/segment/{LIVING[0]}", 200, 1.0, "fleet", "203.0.113.9", [])
request_log.flush(force=True)
incoming = (log_dir(settings.data_path) / "incoming.jsonl").read_text(encoding="utf-8")
check("incoming.jsonl writes the path with the key hidden",
      KEY not in incoming and "/session/(hidden)/" in incoming, incoming[-200:])
import logging                                                      # noqa: E402
src = (ROOT / "edge" / "main.py").read_text(encoding="utf-8")
ns: dict = {"re": re, "logging": logging}
exec(compile(re.search(r"_TOKEN_IN_LINK = .*?\n\n\ndef _hidden.*?return hide_key\(text\)\n", src, re.S)
             .group(0), "main.py", "exec"), ns)
line = ns["_hidden"](f'203.0.113.9:1 - "GET {S}/segment/{LIVING[0]}?access_token={tok} HTTP/1.1" 200')
check("uvicorn's lines (main._hidden): the key and a link's ticket both hidden",
      KEY not in line and tok not in line and "/session/(hidden)/" in line
      and "access_token=(hidden)" in line, line)


from api import log_routes                                          # noqa: E402
kp = key_of(open_with(ticket()))
before = log_routes.read_log("playback", limit=5)
call(f"{BASE}/LIVING_ROOM/session/{kp}/segment/{LIVING[0]}")
after = log_routes.read_log("playback", limit=5)
top = after["entries"][0] if after["entries"] else {}
check("the monitor's log answer puts the playbacks open now on top ('playing', pieces so far), "
      "never their key, and its version moves with them",
      top.get("event") == "playing" and top.get("pieces") == 1 and top.get("viewer") == "carer-7"
      and kp not in json.dumps(after) and before["version"] != after["version"], json.dumps(top))
ps.sessions.stop()


# --------------------------------------------------------------------------
print("\n5. the old ways are gone")
r = call(f"{BASE}/LIVING_ROOM/segment/{LIVING[0]}", query=f"edge_id={EDGE}")
check("/{camera}/segment/{file} with the edge_id: no such route any more (404)", r["status"] == 404,
      str(r["status"]))
check("the recording status list is its own action, under ACCESS_TOKENS (optional: no token is fine)",
      "status" not in ca.ALWAYS_TOKEN and "playback" in ca.ALWAYS_TOKEN
      and ca._LIFE_SECS_FOR["playback"] == 60)

print()
if FAILURES:
    print(f"FAILED: {len(FAILURES)}")
    for f in FAILURES:
        print("  -", f)
    sys.exit(1)
print("all playback-session checks passed")
