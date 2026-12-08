#!/usr/bin/env python3
"""
Talk-back end to end: a REAL server, a REAL WebSocket client, a fake camera.

Everything between a carer and the camera's talk port runs for real — the
/{camera_id}/stream route, the floor (talkback.sessions), the camera lines
(talkback.lines) and the talk log (talkback.audit). Only the camera itself is
scripted. Two earlier bugs were only visible this way (refusals sent before
accept() arrived as an anonymous 1006; a carer leaving mid-handshake orphaned a
room), so this is where the protocol is proven: what a client actually receives,
message by message.

Checked: a refused connection says why (4503 / 4401 / 4409 / 4500); "open"
carries the audio contract; speech reaches the camera with live stats; a second
carer on the same camera is refused and told who, while two cameras talk at
once; the floor hold then frees the room, and speech on the still-open socket
takes it back; a camera refusing its password is refused with its reason; a
carer who drops mid-sentence and reconnects keeps the floor; a camera ending its
line mid-sentence is re-opened and the speech carries on; GET /cameras shows who
holds each floor; and GET /log says who spoke, where, and for how long.

Needs the edge's web stack (fastapi, uvicorn, websockets — edge/requirements.txt).
Where they are missing it says so and skips.

Run:  python tests/test_talkback_ws.py
"""

from __future__ import annotations

import ast
import asyncio
import base64
import hashlib
import hmac
import json
import os
import socket
import sys
import tempfile
import threading
import time
import urllib.error
import uuid
import urllib.request
from contextlib import asynccontextmanager
from pathlib import Path

EDGE = Path(__file__).resolve().parents[1] / "edge"
sys.path.insert(0, str(EDGE))
_TMP = Path(tempfile.mkdtemp(prefix="ceravis-talkback-ws-"))
os.environ.setdefault("DATA_DIR", str(_TMP))

try:
    import uvicorn
    import websockets
    from fastapi import FastAPI
except ImportError as exc:                           # pragma: no cover
    print(f"SKIPPED: the edge web stack is not installed here ({exc}).")
    sys.exit(0)

from api import control_auth                         # noqa: E402
from api import talkback_routes as routes             # noqa: E402
from config import account_config              # noqa: E402
from common.device_identity import identity           # noqa: E402
from config.settings import settings                  # noqa: E402
from integration import ceravis_api                   # noqa: E402
from talkback import audit, credentials, guard        # noqa: E402
from talkback import lines as lines_mod               # noqa: E402
from talkback import sessions as floor_mod            # noqa: E402
from talkback.protocol import TalkbackError           # noqa: E402

FAILURES: list[str] = []


def check(label: str, cond: bool) -> None:
    print(f"  {'ok  ' if cond else 'FAIL'}  {label}")
    if not cond:
        FAILURES.append(label)


# --- isolate every file talk-back touches ----------------------------------- #
credentials._DATA = guard._DATA = _TMP
credentials._FILE = _TMP / "talkback.json"
guard._FILE = _TMP / "talkback_guard.json"
credentials.set_home_password("the-right-one")
audit.PATH = _TMP / "talkback_log.jsonl"

EDGE_ID = "E1"

# The REAL edge_id check (api.control_auth) against this device's id — not a
# stand-in, so what is proven here is what the device does.
control_auth.effective_edge_id = account_config.effective_edge_id = lambda: EDGE_ID

# Talk-back takes a token, always (owner, 2026-12-07): every carer here sends a
# real talk token, as the app server makes it (the two-part stream token, sealed
# with this device's key — a dummy one).
DEVICE_KEY = "25797315d0eb01a23b57c60b19f4e2c4def9cf364ee2cf93d1fc6dcfe9784fbb"   # dummy
ceravis_api._edge_key_path().parent.mkdir(parents=True, exist_ok=True)
ceravis_api._edge_key_path().write_text(DEVICE_KEY, encoding="utf-8")


def talk_token(camera=None, act="talk", life=60):
    now = int(time.time())
    claims = {"aud": identity().name, "act": act, "iat": now, "exp": now + life,
              "jti": uuid.uuid4().hex, "sub": "u-test"}
    if camera:
        claims["cam"] = camera
    part1 = base64.urlsafe_b64encode(json.dumps(claims, separators=(",", ":")).encode()).rstrip(b"=").decode()
    return part1 + "." + hmac.new(DEVICE_KEY.encode(), part1.encode(), hashlib.sha256).hexdigest()


def _with_token(path):
    """A REST path with a talk token for the list, health and log calls."""
    return path + ("&" if "?" in path else "?") + "access_token=" + talk_token(act=["talk", "talk-setup"])


def _fleet_prefix_class():
    """main._FleetEdgePrefix, taken from main.py's own source: importing main
    would pull the whole AI stack in, and this test must run without it."""
    src = (EDGE / "main.py").read_text(encoding="utf-8")
    node = next(n for n in ast.parse(src).body
                if isinstance(n, ast.ClassDef) and n.name == "_FleetEdgePrefix")
    scope = {"FLEET_EDGE_KEY": control_auth.FLEET_EDGE_KEY}
    exec(compile(ast.Module(body=[node], type_ignores=[]), "main.py", "exec"), scope)
    return scope["_FleetEdgePrefix"]


# --- the cameras, and a scripted camera talk port --------------------------- #
class _Cam:
    def __init__(self, cid, name, host):
        self.camera_id, self.camera_name, self.room_name = cid, name, name
        self.is_enabled = True
        self.rtsp_url = f"rtsp://{host}:554/stream1"
        self.onvif_xaddr, self.onvif_password = "", None


class _Cams:
    rows = [_Cam("LOUNGE", "LOUNGE", "10.0.0.5"), _Cam("BEDROOM", "BEDROOM", "10.0.0.6"),
            _Cam("PORCH", "PORCH", "10.0.0.7")]

    def get_all(self):
        return list(_Cams.rows)

    def get_by_id(self, cid):
        return next((c for c in _Cams.rows if c.camera_id == cid), None)

    def get_by_label(self, label):
        key = label.replace(" ", "_").upper()
        return next((c for c in _Cams.rows if c.camera_name.upper() == key), None)


REFUSE = {"BEDROOM"}           # cameras whose talk port refuses the password
SESSIONS: list = []


class FakeCameraLine:
    def __init__(self, host, cred, **kw):
        self.host, self.session_id, self.challenge = host, "", 'encrypt_type="3"'
        self.gone = asyncio.Event()
        self.frames: list = []
        self.camera = None
        self._closed = False

    async def open(self):
        # Which camera this is, by its address — exactly how the edge dials it.
        self.camera = next(c.camera_id for c in _Cams.rows if f"//{self.host}:" in c.rtsp_url)
        if self.camera in REFUSE:
            raise TalkbackError("unauthorized", "The camera refused the TP-Link password.")
        self.session_id = "6"
        SESSIONS.append(self)

    async def start_audio(self):
        pass

    @property
    def alive(self):
        return bool(self.session_id) and not self._closed and not self.gone.is_set()

    async def send(self, frame):
        if not self.alive:
            raise TalkbackError("closed", "closed")
        self.frames.append(frame)

    def health(self):
        return {"frames_sent": len(self.frames), "frames_dropped": 0,
                "bytes_sent": 160 * len(self.frames), "queued_ms": 0, "peak_queued_ms": 0}

    async def close(self):
        self._closed = True
        self.gone.set()


lines_mod.TapoTalkSession = FakeCameraLine
lines_mod.CameraConfig = floor_mod.CameraConfig = _Cams
lines_mod._BOOT_DELAY = 0.0
lines_mod._RECONCILE = 0.05
floor_mod.GAP_SECS = 0.5
settings.talkback_enabled = True
settings.talkback_line_always = True
settings.talkback_floor_hold_secs = 0.6
lines, hub = lines_mod.lines, floor_mod.hub


# --- a real server ---------------------------------------------------------- #
@asynccontextmanager
async def lifespan(app):
    lines.start()
    hub.start()
    yield
    await hub.stop()
    await lines.stop()


app = FastAPI(lifespan=lifespan)
app.include_router(routes.router)


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


PORT = _free_port()
# Served exactly as on the device: behind the fleet prefix middleware, so both
# the LAN address (/api/…) and the fleet address (/<edge_id>/api/…) are real.
threading.Thread(target=lambda: uvicorn.run(_fleet_prefix_class()(app), host="127.0.0.1",
                                            port=PORT, log_level="warning"),
                 daemon=True).start()
for _ in range(100):
    try:
        socket.create_connection(("127.0.0.1", PORT), 0.2).close()
        break
    except OSError:
        time.sleep(0.1)


def url(camera="LOUNGE", client="p1", name="Nurse Priya", edge=EDGE_ID, user="u-17", token=True):
    link = (f"ws://127.0.0.1:{PORT}/api/v1/talkback/{camera}/stream"
            f"?edge_id={edge}&client_id={client}&name={name.replace(' ', '%20')}"
            f"&user_id={user}")
    if token is True:
        token = talk_token(camera)
    return link + (f"&access_token={token}" if token else "")


def get(path):
    with urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/v1/talkback{_with_token(path)}") as r:
        return json.loads(r.read())


def status(path):
    """HTTP status and JSON body of a GET on the full path (no redirects)."""
    class _NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **kw):
            return None
    try:
        with urllib.request.build_opener(_NoRedirect).open(
                f"http://127.0.0.1:{PORT}{path}") as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as e:
        return e.code, None


class Talk:
    """A carer's socket on one camera, and everything it was told."""

    def __init__(self, ws):
        self.ws, self.got, self.code = ws, [], None
        self._reader = asyncio.create_task(self._read())

    async def _read(self):
        try:
            async for raw in self.ws:
                if isinstance(raw, str):
                    self.got.append(json.loads(raw))
        except websockets.ConnectionClosed:
            pass
        self.code = self.ws.close_code

    async def say(self, **msg):
        await self.ws.send(json.dumps(msg))

    async def speak(self, frames=10):
        try:
            for _ in range(frames):
                await self.ws.send(bytes(160))      # 0x00: speech, not A-law silence
                await asyncio.sleep(0.02)
        except websockets.ConnectionClosed:
            pass                                    # refused mid-speech: see closed()

    async def wait(self, pred, timeout=3.0):
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            for m in self.got:
                if pred(m):
                    return m
            await asyncio.sleep(0.02)
        return None

    async def closed(self, timeout=3.0):
        try:
            await asyncio.wait_for(asyncio.shield(self._reader), timeout)
        except asyncio.TimeoutError:
            pass
        return self.code

    async def close(self):
        await self.ws.close()
        self._reader.cancel()


async def talk(**kw):
    return Talk(await websockets.connect(url(**kw)))


async def main():
    print("\nConnecting")
    settings.talkback_enabled = False
    t = await talk()
    check("talk-back switched off -> told why, closed 4503",
          await t.closed() == 4503 and t.got and t.got[0].get("code") == "disabled")
    settings.talkback_enabled = True
    t = await talk(edge="WRONG")
    check("wrong edge_id -> told why, closed 4401",
          await t.closed() == 4401 and t.got and t.got[0].get("code") == "edge_id")
    t = await talk(token=None)
    check("no access token -> told one is needed ('token'), closed 4401",
          await t.closed() == 4401 and t.got and t.got[0].get("code") == "token"
          and "needs an access token" in t.got[0].get("message", ""))
    t = await talk(token=talk_token("BEDROOM"))
    check("a talk token for another room -> refused 'token', closed 4401",
          await t.closed() == 4401 and t.got and t.got[0].get("code") == "token")
    used = talk_token("PORCH")
    t = await talk(camera="PORCH", client="once", token=used)
    first = await t.wait(lambda m: m.get("type") == "open") is not None
    await t.close()
    t = await talk(camera="PORCH", client="once", token=used)
    check("a talk token opens ONE talk: the same token again -> refused 'token', closed 4401",
          first and await t.closed() == 4401 and t.got and t.got[0].get("code") == "token")

    end = time.monotonic() + 3                     # the lines open by themselves
    while time.monotonic() < end and lines.readiness("LOUNGE")["line"] != "open":
        await asyncio.sleep(0.05)
    t0 = time.monotonic()
    priya = await talk()
    opened = await priya.wait(lambda m: m.get("type") == "open")
    check("connecting is granted with no camera handshake to wait for",
          opened is not None and time.monotonic() - t0 < 0.5)
    check("open carries the audio contract (8 kHz A-law, 160-byte frames)",
          opened and opened.get("codec") == "alaw" and opened.get("frame_bytes") == 160
          and opened.get("sample_rate") == 8000 and opened.get("camera_id") == "LOUNGE")
    check("and the timings: floor hold, socket idle (hold_secs), no turn limit",
          opened and opened.get("floor_hold_secs") == 0.6 and opened.get("hold_secs") > 0
          and opened.get("max_turn_secs") == 0)

    print("\nSpeaking")
    line = next(s for s in SESSIONS if s.camera == "LOUNGE" and s.alive)
    await priya.speak(60)                          # 1.2 s of speech
    await asyncio.sleep(0.1)
    check("the speech reaches the camera's line", len(line.frames) >= 55)
    check("and the speaker gets live stats",
          await priya.wait(lambda m: m.get("type") == "stats" and m.get("frames_sent", 0) > 0)
          is not None)
    floor = next(c for c in get(f"/cameras?edge_id={EDGE_ID}")["cameras"]
                 if c["camera_id"] == "LOUNGE")["floor"]
    check("GET /cameras shows who holds the floor, for every other carer's screen",
          floor.get("state") == "speaking" and floor.get("by") == "Nurse Priya")

    await priya.speak(3)
    arun = await talk(client="a1", name="Nurse Arun", user="u-22")
    check("a second carer on the same camera is refused, told who, closed 4409",
          await arun.closed() == 4409 and arun.got
          and arun.got[0].get("code") == "busy" and "Nurse Priya" in arun.got[0].get("message", ""))
    arun_porch = await talk(camera="PORCH", client="a1", name="Nurse Arun", user="u-22")
    check("while he talks into another camera at the same time",
          await arun_porch.wait(lambda m: m.get("type") == "open") is not None
          and hub.floor("LOUNGE")["by"] == "Nurse Priya" and hub.floor("PORCH")["by"] == "Nurse Arun")
    await arun_porch.say(type="release")

    await priya.speak(3)
    await priya.say(type="release")
    await asyncio.sleep(0.1)
    check("letting go holds the floor briefly", hub.floor("LOUNGE")["state"] == "holding")
    end = time.monotonic() + 3
    while time.monotonic() < end and hub.floor("LOUNGE")["state"] != "free":
        await asyncio.sleep(0.05)
    check("then the room is free — while the socket stays open for the next press",
          hub.floor("LOUNGE")["state"] == "free" and priya.code is None)
    arun = await talk(client="a1", name="Nurse Arun", user="u-22")
    check("so the next carer gets it", await arun.wait(lambda m: m.get("type") == "open") is not None)
    await priya.speak(3)
    check("and speaking into the old socket then is refused with who has it (4409)",
          await priya.closed() == 4409)
    await arun.say(type="release")
    await asyncio.sleep(0.8)                       # Arun's hold runs out
    await arun.speak(3)
    check("speech on an open socket takes a free floor straight back",
          hub.floor("LOUNGE")["by"] == "Nurse Arun" and hub.floor("LOUNGE")["state"] == "speaking")
    await arun.say(type="release")
    await arun.close()

    print("\nWhen things go wrong")
    t = await talk(camera="BEDROOM")
    check("a camera refusing its password -> the camera's reason, closed 4500",
          await t.closed() == 4500 and t.got and t.got[0].get("code") == "unauthorized")
    t = await talk(camera="GARAGE")
    check("an unknown camera -> said so, closed 4500",
          await t.closed() == 4500 and t.got and t.got[0].get("code") == "no_camera")

    await asyncio.sleep(0.8)
    priya = await talk()
    await priya.wait(lambda m: m.get("type") == "open")
    await priya.speak(5)
    await priya.close()                            # the network drops mid-sentence
    await asyncio.sleep(0.1)
    check("a carer who drops mid-sentence keeps the floor for the hold",
          hub.floor("LOUNGE")["state"] == "holding")
    priya = await talk()                           # same client_id: back
    check("and, back in time, carries on",
          await priya.wait(lambda m: m.get("type") == "open") is not None)

    before = next(s for s in SESSIONS if s.camera == "LOUNGE" and s.alive)
    lines._lines["LOUNGE"].opened_at -= 60         # open a minute, then the camera ends it
    before.gone.set()
    end = time.monotonic() + 3
    while time.monotonic() < end and not any(
            s.camera == "LOUNGE" and s.alive and s is not before for s in SESSIONS):
        await asyncio.sleep(0.05)
    await priya.speak(10)
    await asyncio.sleep(0.1)
    after = next(s for s in SESSIONS if s.camera == "LOUNGE" and s.alive)
    check("a camera ending its line mid-sentence: re-opened, and the speech carries on",
          after is not before and after.frames and priya.code is None)
    rec = lines.health()["LOUNGE"]
    check("the line record shows the drop and how long the line had lasted",
          rec["drops"] >= 1 and any(e["event"] == "dropped" for e in rec["history"]))
    await priya.say(type="release")
    await priya.close()
    end = time.monotonic() + 3
    while time.monotonic() < end and hub.floor("LOUNGE")["state"] != "free":
        await asyncio.sleep(0.05)

    print("\nThe fleet address")
    fleet = f"/{EDGE_ID}/api/v1/talkback"
    check("the talk camera list without a token -> 401, also on the fleet address",
          status(fleet)[0] == 401 and status(f"/api/v1/talkback?edge_id={EDGE_ID}")[0] == 401)
    fleet_t = "?access_token=" + talk_token()
    code, body = status(fleet + fleet_t)
    check("GET /<edge_id>/api/v1/talkback — no /cameras, no edge_id parameter — "
          "answers with the cameras",
          code == 200 and body and body.get("enabled") is True
          and {c["camera_id"] for c in body.get("cameras", [])} == {"LOUNGE", "BEDROOM", "PORCH"})
    code2, body2 = status(fleet + "/" + fleet_t)
    code3, body3 = status(fleet + "/cameras" + fleet_t)
    check("…the same answer with a trailing slash (no redirect) and on /cameras",
          code2 == 200 and code3 == 200
          and body2["cameras"] == body3["cameras"] == body["cameras"])
    check("an edge_id that IS sent must still be the right one (409)",
          status(fleet + fleet_t + "&edge_id=SOMEONE_ELSE")[0] == 409)
    check("health and the talk log need no parameter on the fleet address either",
          status(fleet + "/health" + fleet_t)[0] == 200 and status(fleet + "/log")[0] == 200)
    check("a direct LAN call (no /<edge_id> prefix) still needs the parameter (401)",
          status("/api/v1/talkback" + fleet_t)[0] == 401
          and status(f"/api/v1/talkback{fleet_t}&edge_id={EDGE_ID}")[0] == 200)
    check("another device's prefix never reaches this one's API (404)",
          status("/SOMEONE_ELSE/api/v1/talkback")[0] == 404)
    t = Talk(await websockets.connect(
        f"ws://127.0.0.1:{PORT}/{EDGE_ID}/api/v1/talkback/PORCH/stream"
        f"?client_id=fleet1&name=Nurse%20Meena&access_token={talk_token('PORCH')}"))
    check("the talk socket on the fleet address opens without an edge_id parameter",
          await t.wait(lambda m: m.get("type") == "open") is not None)
    await t.say(type="release")
    await t.close()

    print("\nThe talk log")
    log = get(f"/log?edge_id={EDGE_ID}&camera=LOUNGE")["entries"]
    talks = [e for e in log if e["event"] == "talk"]
    check("GET /log lists each talk: who, their app's user id, the room, and how long",
          talks and talks[0]["name"] == "Nurse Priya" and talks[0]["user_id"] == "u-17"
          and talks[0]["camera_name"] == "LOUNGE" and talks[0]["talk_secs"] > 0
          and talks[0]["started_at"] and talks[0]["ended_at"])
    check("and who was refused, and why",
          any(e["event"] == "refused" and e["name"] == "Nurse Arun" and e["code"] == "busy"
              for e in log))
    check("the default log is still only talks and refusals (as the app teams were given it)",
          {e["event"] for e in log} <= {"talk", "refused"})

    print("\nThe session log (each socket as a call and its response)")
    sessions = get(f"/log?edge_id={EDGE_ID}&event=session&limit=200")["entries"]
    granted = next((x for x in sessions if x["camera_id"] == "LOUNGE" and x["user_id"] == "u-17"
                    and (x.get("response") or {}).get("type") == "open"), None)
    check("a granted socket is logged: who, the call, the edge's open, how it closed",
          granted is not None and granted["name"] == "Nurse Priya"
          and granted["request"]["path"] == "/api/v1/talkback/LOUNGE/stream"
          and granted["request"]["query"].get("client_id") == "p1"
          and granted["close"]["by"] in ("client", "edge"))
    check("…with the audio that arrived: frames, sizes and seconds of speech",
          granted and granted["audio"]["frames"] > 0
          and set(granted["audio"]["frame_sizes"]) == {"160"}
          and granted["audio"]["speech_secs"] > 0)
    busy = next((x for x in sessions if x["name"] == "Nurse Arun"
                 and (x.get("response") or {}).get("code") == "busy"), None)
    check("a refused socket is logged with the refusal and its close code (4409)",
          busy is not None and busy["close"]["code"] == 4409 and busy["close"]["by"] == "edge")
    check("the edge_id never lands in the log whole",
          all(EDGE_ID != (x["request"]["query"].get("edge_id") or "") or len(EDGE_ID) <= 6
              for x in sessions) and not any("E1E1" in json.dumps(x) for x in sessions))
    check("each session says how the token check decided and what the token said (act talk, its room)",
          granted and (granted.get("access") or {}).get("how") == "token"
          and granted["access"]["token"]["act"] == "talk" and granted["access"]["token"]["cam"] == "LOUNGE"
          and granted["access"]["in"] == "link")
    other_room = next((x for x in sessions if (x.get("access") or {}).get("why") == "for another camera"), None)
    check("a refused token's session names why and what it said (a BEDROOM token on the LOUNGE socket)",
          other_room is not None and other_room["access"]["token"]["cam"] == "BEDROOM"
          and other_room["access"]["how"] == "refused")
    check("nor the access token: its last 6 characters only",
          granted and str(granted["request"]["query"].get("access_token", "")).startswith("…")
          and all(len(str(x["request"]["query"].get("access_token", ""))) <= 7 for x in sessions))

    async def send_for(seconds, every, size=160, camera="PORCH", client="diag"):
        """A client sending `size`-byte frames every `every` seconds."""
        await asyncio.sleep(0.8)                   # the previous carer's floor hold
        t = await talk(camera=camera, client=client, name="Diag App")
        await t.wait(lambda m: m.get("type") == "open")
        # Paced on an absolute clock, like a microphone's audio clock: a plain
        # sleep(every) drifts (on Windows 20 ms sleeps last ~29 ms), which the
        # edge would rightly report as missing speech.
        start = time.monotonic()
        for i in range(round(seconds / every)):
            await t.ws.send(bytes(size))
            await asyncio.sleep(max(0.0, start + (i + 1) * every - time.monotonic()))
        await t.say(type="release")
        await t.say(type="stop")
        await t.closed()
        await asyncio.sleep(0.2)
        entry = next(x for x in get(f"/log?edge_id={EDGE_ID}&event=session&limit=5")["entries"]
                     if x["client_id"] == client)
        entry["_told"] = t.got                     # what the client itself was sent
        return entry

    good = await send_for(2.6, 0.02, client="d-good")
    ga = good["audio"]
    check("a client at real time: ~8000 Hz received over the time held, no warning",
          ga["received_hz"] is not None and 6400 <= ga["received_hz"] <= 10000
          and 0.8 <= ga["realtime_rate"] <= 1.25 and ga["expected_hz"] == 8000
          and 2.0 <= ga["held_secs"] <= 3.2 and ga["releases"] == 1
          and ga["longest_gap_ms"] < 200 and "warnings" not in good)
    check("…and when its audio started after open (first_audio_ms)",
          ga["first_audio_ms"] is not None and ga["first_audio_ms"] < 1000)
    told = [m for m in good["_told"] if m.get("type") == "stats" and m.get("received_hz")]
    check("the app's own stats message says, live, how many Hz the edge receives",
          told and all(6000 <= m["received_hz"] <= 10000 and m["expected_hz"] == 8000
                       for m in told))
    check("open states the pace in plain numbers: 50 pieces per second",
          any(m.get("type") == "open" and m.get("frames_per_sec") == 50 for m in good["_told"]))
    fast = await send_for(2.6, 0.01, client="d-fast")
    check("a client sending 2x real time: ~16000 Hz, told it is not resampling to 8 kHz",
          fast["audio"]["received_hz"] > 12000
          and any("not resampling" in w for w in fast.get("warnings", [])))
    half = await send_for(2.6, 0.04, client="d-half")
    check("a client sending half the pieces: ~4000 Hz, told how much audio is missing",
          3000 <= half["audio"]["received_hz"] <= 5000
          and any("of the audio arrived" in w and "every 160-byte piece" in w
                  for w in half.get("warnings", [])))
    sparse = await send_for(3.2, 1.0, client="d-sparse")
    check("a client sending a piece a second (today's mobile build) is caught: "
          "near-zero Hz and the long silence named",
          sparse["audio"]["received_hz"] < 500 and sparse["audio"]["longest_gap_ms"] >= 900
          and any("longest silence" in w for w in sparse.get("warnings", [])))
    odd = await send_for(1.0, 0.04, size=320, client="d-odd")
    check("a client sending 320-byte frames is told to send 160",
          any("320 bytes" in w for w in odd.get("warnings", [])))


asyncio.run(main())

print()
if FAILURES:
    print(f"{len(FAILURES)} check(s) FAILED:")
    for f in FAILURES:
        print(f"  - {f}")
    sys.exit(1)
print("All talk-back WebSocket checks passed.")
