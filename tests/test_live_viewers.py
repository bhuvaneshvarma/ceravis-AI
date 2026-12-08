#!/usr/bin/env python3
"""
Who watched live video, and the video server's log in plain words.

  1. the plain view (livestream/mediamtx_log_plain): a camera's drop and return
     is ONE event with its cause; quick drops of one camera for one cause merge;
     a long outage and one still going (on top, "now"); a viewing from start to
     end with its network (never an address) and the viewer the edge let in;
     refusals and attempts on a camera that was not streaming are grouped;
     recordings; a reader on the device falling behind; routine lines counted,
     not shown; a line not understood shown as it is; a video server restart
     ends what was open; the edge_id never appears; how a viewing ended
  2. the viewer log (livestream/viewers): a viewing let in is followed in
     MediaMTX's session list and written when it leaves it — when, how long,
     network, picture, bytes, and how it ended from the video server's log; one
     that never showed up; MediaMTX gone quiet; the app stopping; a refusal is
     written at once, the player page marked; what is open now
  3. MediaMTX's question (api/control_auth.media_decision) writes every answer:
     the viewer is the token's `sub`, also for a token refused once its seal
     checked out; none for a token that is not sealed with this device's key
  4. GET /api/v1/logs/viewers (open viewings first, its version moves with
     them) and /api/v1/logs/mediamtx?plain=1
  5. mediamtx.log is kept, not deleted: past 5 MB it rotates to .1 and .2, and
     MediaMTX (writing in append mode) writes on at the start of the emptied file

    python tests/test_live_viewers.py
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "edge"))
_TMP = Path(tempfile.mkdtemp(prefix="ceravis-viewers-"))
os.environ["DATA_DIR"] = str(_TMP)

from api import control_auth as ca                                  # noqa: E402
from api import log_routes as lr                                    # noqa: E402
from common.device_identity import identity                         # noqa: E402
from common.logbook import log_dir                                  # noqa: E402
from config.settings import settings                                # noqa: E402
from integration import ceravis_api                                 # noqa: E402
from livestream import mediamtx_client, mediamtx_supervisor         # noqa: E402
from livestream import mediamtx_log_plain as plain                  # noqa: E402
from livestream import viewers as vmod                              # noqa: E402

FAILURES: list[str] = []


def check(label: str, ok: bool, detail: str = "") -> None:
    print(f"  {'ok  ' if ok else 'FAIL'}  {label}{('  — ' + str(detail)[:300]) if detail else ''}")
    if not ok:
        FAILURES.append(label)


EDGE = "Q9xY7-example-edge-id-not-real-0123456789AB"      # 43 characters, like a real one
DEVICE_KEY = "25797315d0eb01a23b57c60b19f4e2c4def9cf364ee2cf93d1fc6dcfe9784fbb"   # dummy
ME = identity().name
(_TMP / ceravis_api.EDGE_KEY_FILE).write_text(DEVICE_KEY, encoding="utf-8")


def at(clock: str, text: str) -> str:
    return f"2026/12/07 {clock} {text}"


def L(clock: str, level: str, body: str) -> str:
    return at(clock, f"{level} {body.replace('EDGE', EDGE)}")


print("\n1. the video server's log in plain words")
check("where a viewer is, never the address",
      [plain.network(c) for c in ("srflx/udp/49.37.1.2/5000", "prflx/udp/1.2.3.4/9", "relay/udp/3.3.3.3/1",
                                  "host/udp/10.42.0.17/5000", "host/udp/192.168.0.40/5000",
                                  "host/udp/8.8.8.8/1", "host/udp/abc.local/1", "", "junk")]
      == ["internet", "internet", "internet (relayed)", "hotspot", "home network", "internet",
          "local network", None, None])

LINES = [
    L("09:00:00", "INF", "MediaMTX v1.9.3"),
    L("09:00:00", "INF", "[RTSP] listener opened on 127.0.0.1:8554 (TCP)"),
    # a quick drop, then two more of the same cause: one event
    L("09:01:00", "ERR", "[path EDGE/LOUNGE] [RTSP source] buffer length exceeds 64"),
    L("09:01:06", "INF", "[path EDGE/LOUNGE] [RTSP source] ready: 2 tracks (H264, G711)"),
    L("09:05:00", "ERR", "[path EDGE/LOUNGE] [RTSP source] invalid URL (\x01\x02garbage)"),
    L("09:05:04", "INF", "[path EDGE/LOUNGE] [RTSP source] ready: 2 tracks (H264, G711)"),
    L("09:09:00", "ERR", "[path EDGE/LOUNGE] [RTSP source] empty method"),
    L("09:09:09", "INF", "[path EDGE/LOUNGE] [RTSP source] ready: 2 tracks (H264, G711)"),
    # the living room unreachable for 40 minutes
    L("09:10:00", "ERR", "[path EDGE/LIVING_ROOM] [RTSP source] dial tcp 192.168.0.250:554: connect: no route to host"),
    L("09:10:05", "ERR", "[path EDGE/LIVING_ROOM] [RTSP source] dial tcp 192.168.0.250:554: connect: no route to host"),
    L("09:50:00", "INF", "[path EDGE/LIVING_ROOM] [RTSP source] ready: 2 tracks (H264, G711)"),
    # a viewing over the internet, slow for a moment
    L("10:00:00", "INF", "[WebRTC] [session aaaa1111] created by 127.0.0.1:40000"),
    L("10:00:01", "INF", "[WebRTC] [session aaaa1111] peer connection established, local candidate: "
                         "srflx/udp/13.0.0.1/5000, remote candidate: srflx/udp/49.37.1.2/6000"),
    L("10:00:01", "INF", "[WebRTC] [session aaaa1111] is reading from path 'EDGE/LOUNGE', 2 tracks (H264, G711)"),
    L("10:01:00", "WAR", "[WebRTC] [session aaaa1111] write queue is full"),
    L("10:03:19", "INF", "[WebRTC] [session aaaa1111] closed: terminated"),
    # three refused within two minutes: one event
    L("10:10:00", "INF", "[WebRTC] [session bbbb0001] created by 127.0.0.1:40001"),
    L("10:10:00", "INF", "[WebRTC] [session bbbb0001] closed: authentication failed: server replied with code 403"),
    L("10:10:30", "INF", "[WebRTC] [session bbbb0002] created by 127.0.0.1:40001"),
    L("10:10:30", "INF", "[WebRTC] [session bbbb0002] closed: authentication failed: server replied with code 403"),
    L("10:11:00", "INF", "[WebRTC] connection 127.0.0.1:40002 failed to authenticate: authentication failed"),
    # asked for a camera that was not streaming
    L("10:20:00", "INF", "[WebRTC] [session cccc0001] created by 127.0.0.1:40003"),
    L("10:20:00", "INF", "[WebRTC] [session cccc0001] closed: no one is publishing to path 'EDGE/LOUNGE'"),
    L("10:20:09", "INF", "[WebRTC] [session cccc0002] created by 127.0.0.1:40003"),
    L("10:20:09", "INF", "[WebRTC] [session cccc0002] closed: no one is publishing to path 'EDGE/LOUNGE'"),
    # a recording, a reader on the device falling behind, routine lines
    L("10:30:00", "INF", "[path LOUNGE-aac] [recorder] recording 2 tracks (H264, MPEG-4 Audio)"),
    L("10:30:33", "INF", "[path LOUNGE-aac] [recorder] recording stopped"),
    L("10:31:00", "INF", "[RTSP] [session dddd0001] is reading from path 'EDGE/LOUNGE', with TCP, 2 tracks"),
    L("10:31:01", "WAR", "[RTSP] [session dddd0001] write queue is full"),
    L("10:31:02", "WAR", "[RTSP] [session dddd0001] write queue is full"),
    L("10:31:03", "INF", "[RTSP] [conn 127.0.0.1:5555] opened"),
    L("10:31:04", "INF", "[path LOUNGE-aac] runOnInit command exited: command exited with code 0"),
    L("10:31:05", "INF", "reloading configuration (API request)"),
    "[h264 @ 0xaaaad1ca0c10] SEI type 764 size 272 truncated at 256",
    "    Last message repeated 2 times",
    L("10:31:06", "ERR", "[API] path not found"),
    # a line nobody taught the reader
    L("10:40:00", "ERR", "[path EDGE/LOUNGE] something new went wrong"),
    # a viewer on the hotspot, still watching; the lounge away, still trying
    L("10:50:00", "INF", "[WebRTC] [session eeee0001] created by 127.0.0.1:40005"),
    L("10:50:01", "INF", "[WebRTC] [session eeee0001] peer connection established, local candidate: "
                         "host/udp/10.42.0.1/5000, remote candidate: host/udp/10.42.0.23/6000"),
    L("10:50:01", "INF", "[WebRTC] [session eeee0001] is reading from path 'EDGE/LIVING_ROOM', 2 tracks (H264, G711)"),
    L("10:55:00", "ERR", "[path EDGE/LOUNGE] [RTSP source] TCP timeout"),
    L("10:55:10", "ERR", "[path EDGE/LOUNGE] [RTSP source] TCP timeout"),
    L("10:58:00", "INF", "[path LIVING_ROOM-aac] [recorder] recording 2 tracks (H265, MPEG-4 Audio)"),
]
NOTES = {"aaaa1111": {"viewer": "u-17", "camera": "LOUNGE"},
         "bbbb0001": {"event": "refused", "reason": "no access token", "camera": "LIVING_ROOM"},
         "bbbb0002": {"event": "refused", "reason": "no access token", "camera": "LIVING_ROOM"},
         "eeee0001": {"viewer": "console", "camera": "LIVING_ROOM"}}
r = plain.translate(LINES, 100, NOTES)
ev = r["events"]
by = lambda kind: [e for e in ev if e["kind"] == kind]
text = lambda kind: [e["text"] for e in by(kind)]

check("what is happening now comes first: the lounge away, the living room watched and recorded",
      [e["now"] for e in ev[:3]] == [True] * 3 and not any(e["now"] for e in ev[3:])
      and {e["kind"] for e in ev[:3]} == {"camera", "viewer", "recording"}, [e["text"] for e in ev[:3]])
cams = by("camera")
check("a camera still away: a problem, with its cause and its tries",
      cams[0]["now"] and cams[0]["level"] == "error"
      and cams[0]["text"] == "Lounge camera is away — it went silent (stopped sending); since 10:55:00, "
                             "still trying (2 attempts)", cams[0]["text"])
check("a 40-minute outage: one event, a problem, why and for how long",
      any(e["level"] == "error" and e["text"].startswith("Living Room camera dropped — could not be reached "
          "(unplugged, switched off or off the Wi-Fi); back after 40 min") for e in cams), text("camera"))
blips = [e for e in cams if "3 times" in e["text"]]
check("three quick drops of the lounge — scrambled data each time — are ONE event",
      len(blips) == 1 and blips[0]["level"] == "warn"
      and "its data arrived scrambled (weak Wi-Fi?); each time back within 9 s (19 s away in all)" in blips[0]["text"]
      and blips[0]["ts"].startswith("2026-12-07T09:01:00") and blips[0]["until"].startswith("2026-12-07T09:09:09"),
      text("camera"))
seen = [e for e in by("viewer") if e.get("session") == "aaaa1111"]
check("a viewing: room, how long, who, where, how it ended — and the picture skipped once",
      len(seen) == 1 and seen[0]["text"] == "Lounge watched for 3 min 19 s — viewer u-17, over the internet · "
      "ended: closed by the viewer's app · picture skipped 1× (connection too slow)"
      and seen[0]["level"] == "warn" and seen[0]["secs"] == 199, seen)
live = [e for e in by("viewer") if e.get("session") == "eeee0001"]
check("a viewing still going: this device's console, on the hotspot",
      len(live) == 1 and live[0]["now"] and live[0]["text"] == "Living Room being watched now — "
      "this device's console, on the device's hotspot", live)
check("refusals within two minutes: one event, the reason the edge knew, the room",
      text("refused") == ["3 viewing attempts refused — no access token · Living Room"], text("refused"))
check("attempts on a camera that was not streaming: one event",
      text("offline") == ["2 attempts to watch Lounge while its camera was not streaming"], text("offline"))
check("a recording, start to stop",
      "Recorded Lounge for 33 s" in text("recording") and "Recording Living Room now" in text("recording"))
check("a reader on this device falling behind",
      text("slow") == ["A reader on this device fell behind on Lounge (the AI or the recorder) — "
                       "picture skipped 2×"], text("slow"))
check("a line not understood is shown as it is, never hidden",
      [(e["level"], e["text"]) for e in by("other")] == [("error", "[path LOUNGE] something new went wrong")],
      by("other"))
check("routine lines are counted, not shown",
      r["routine"].get("the device's own readers (AI, recorder, snapshots)") == 2
      and r["routine"].get("the audio converter restarting") == 1
      and r["routine"].get("audio converter output and camera notes") == 2
      and r["routine"].get("settings reloaded (recording follows people)") == 1
      and r["routine"].get("the app's questions to the video server") == 1
      and r["routine"].get("video server starting and stopping") == 1, r["routine"])
check("the video server's start is told", text("server") == ["Video server started (MediaMTX v1.9.3)"])
check("the edge_id never appears in the plain answer, its raw lines included", EDGE not in json.dumps(r))
check("what the plain view says is printable (control bytes only in the raw lines kept)",
      "\\u0001" not in json.dumps([{k: v for k, v in e.items() if k != "raw"} for e in ev]))
check("each event keeps its raw lines, the camera path read without the edge_id",
      all(e["raw"] for e in ev) and any("[path LOUNGE]" in line for e in ev for line in e["raw"]))
stop = plain.translate(LINES + [L("11:00:00", "INF", "[WebRTC] listener is closing"),
                                L("11:00:00", "INF", "waiting for running hooks")], 100, NOTES)
check("the video server's shutting-down lines are routine, not events",
      stop["routine"].get("video server starting and stopping") == 3
      and stop["kinds"].get("other") == r["kinds"].get("other"), (stop["routine"], stop["kinds"]))
check("the raw view takes the edge_id out too",
      plain.without_edge_id(L("10:00:00", "ERR", f"[path {EDGE}/LOUNGE] [RTSP source] EOF"))
      == L("10:00:00", "ERR", "[path LOUNGE] [RTSP source] EOF"))
check("the summary: lines read, the window, kinds, problems",
      r["lines"] == len(LINES) and r["from"].startswith("2026-12-07T09:00:00")
      and r["to"].startswith("2026-12-07T10:58:00") and r["problems"] >= 6 and r["kinds"]["viewer"] == 2)
check("limit: the newest events only", len(plain.translate(LINES, 3)["events"]) == 3)
restart = plain.translate(LINES + [L("11:00:00", "INF", "MediaMTX v1.9.3")], 100, NOTES)["events"]
check("a video server restart ends what it had open — nothing is 'now' any more",
      not any(e["now"] for e in restart)
      and any("until the video server restarted" in e["text"] for e in restart if e["kind"] == "camera"),
      [e["text"] for e in restart][:4])
end = plain.session_end("aaaa1111", LINES)
check("how a viewing ended, from the log: its time and plain words",
      end and end[0].startswith("2026-12-07T10:03:19") and end[1] == "closed by the viewer's app"
      and plain.session_end("ffff0000", LINES) is None, end)
check("durations read as a person says them",
      [plain.span(s) for s in (5, 60, 198, 2400, 3900)] == ["5 s", "1 min", "3 min 18 s", "40 min", "1 h 5 min"])

print("\n2. the viewer log")
LOG = log_dir(settings.data_path) / vmod.LOG_NAME
MTX_LOG = mediamtx_supervisor.log_path()
vmod.POLL_SECS = 0.02
vmod._UNSEEN_SECS = 0.2
v = vmod.Viewers()
SESSIONS: dict | None = {}
mediamtx_client.webrtc_sessions = lambda: None if SESSIONS is None else dict(SESSIONS)


def lines() -> list[dict]:
    return [json.loads(x) for x in LOG.read_text(encoding="utf-8").splitlines()] if LOG.exists() else []


def wait(cond, secs: float = 3.0) -> bool:
    end = time.monotonic() + secs
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.01)
    return False


sid = "0f1e2d3c-1111-4222-8333-944455556666"
rev = v.revision
SESSIONS[sid] = {"id": sid, "peerConnectionEstablished": False}     # MediaMTX lists it before it asks
vmod.POLL_SECS = 0.5                    # the follower's first read comes well after the check below
v.started(sid, "LOUNGE", {"sub": "u-17"}, "header")
vmod.POLL_SECS = 0.02
check("a viewing let in is open, but 'watching' only once MediaMTX's list confirms it",
      not v.watching() and len(v.watching(unconfirmed=True)) == 1 and v.revision > rev)
check("...then: who, where, how the token came", wait(lambda: len(v.watching()) == 1)
      and v.watching()[0]["event"] == "watching" and v.watching()[0]["viewer"] == "u-17"
      and v.watching()[0]["camera"] == "LOUNGE" and v.watching()[0]["session"] == "0f1e2d3c"
      and v.watching()[0]["token_in"] == "header", v.watching())
SESSIONS[sid] = {"id": sid, "peerConnectionEstablished": True, "bytesSent": 41_200_000,
                 "remoteCandidate": "srflx/udp/49.37.1.2/6000"}
check("while MediaMTX serves it, its figures are followed",
      wait(lambda: (v.watching() or [{}])[0].get("connected") is True)
      and v.watching()[0]["network"] == "internet" and v.watching()[0]["sent_mb"] == 41.2)
MTX_LOG.write_text(at("11:00:07", "INF [WebRTC] [session 0f1e2d3c] closed: peer connection closed\n"),
                   encoding="utf-8")
del SESSIONS[sid]
check("once it leaves MediaMTX's list it is written, how it ended from the video server's log",
      wait(lambda: len(lines()) == 1) and not v.watching())
w = lines()[0]
check("...the line: event, room, viewer, session, start, end, connected, network, MB, how it ended",
      w["event"] == "watched" and w["camera"] == "LOUNGE" and w["viewer"] == "u-17"
      and w["session"] == "0f1e2d3c" and w["ended"] == "the viewer left, or their connection dropped"
      and w["ended_at"].startswith("2026-12-07T11:00:07") and w["ts"] == w["ended_at"]
      and w["connected"] is True and w["network"] == "internet" and w["sent_mb"] == 41.2
      and "watched_secs" in w and w["token_in"] == "header", w)
check("...and the follower stops when nobody watches", wait(lambda: v._thread is None))

v.started("deadbeef-0000-4000-8000-000000000000", "LIVING_ROOM", {"sub": "console"}, "header")
check("let in but not in MediaMTX's list (a camera not streaming ends it at once): never "
      "'watching', written as never connected at the first list read without it",
      not v.watching() and wait(lambda: len(lines()) == 2) and lines()[1]["connected"] is False
      and lines()[1]["viewer"] == "console" and lines()[1]["ended"] == "ended", lines()[-1:])
vmod._SILENT_POLLS = 3
SESSIONS = None
v.started("cafe0000-0000-4000-8000-000000000000", "LOUNGE", {}, "link")
check("MediaMTX not answering: the viewing ends, and says so",
      wait(lambda: len(lines()) == 3) and lines()[2]["ended"] == "the video server stopped answering"
      and lines()[2]["viewer"] is None and lines()[2]["token_in"] == "link", lines()[-1:])
SESSIONS = {"beef0000-0000-4000-8000-000000000000": {"peerConnectionEstablished": True}}
v.started("beef0000-0000-4000-8000-000000000000", "LOUNGE", {"sub": "u-3"}, "header")
v.stop()
check("the app stopping writes every viewing open", lines()[-1]["ended"] == "the CERAVIS app stopped"
      and lines()[-1]["viewer"] == "u-3" and not v.watching())
v.refused("1234abcd-0000-4000-8000-000000000000", "LOUNGE", ca.REPEATED, {"sub": "u-9"}, "header")
v.refused(None, "LIVING_ROOM", "no access token", {}, None)
check("a refusal is written at once: who when the token said, why; the player page marked",
      lines()[-2] == {**lines()[-2], "event": "refused", "camera": "LOUNGE", "viewer": "u-9",
                      "reason": ca.REPEATED, "session": "1234abcd"} and "page" not in lines()[-2]
      and lines()[-1]["page"] is True and lines()[-1]["viewer"] is None and lines()[-1]["session"] is None)
v.started(None, "LOUNGE", {"sub": "u-1"}, "header")
check("MediaMTX's question about its own page (no session) opens no viewing", not v.watching())
check("by session: the log's lines and the open viewings, for the plain view",
      v.by_session()["1234abcd"]["reason"] == ca.REPEATED and v.by_session()["0f1e2d3c"]["viewer"] == "u-17")

print("\n3. MediaMTX's question writes every answer")
vmod.viewers = lr.viewers = v          # the one instance, for media_decision and the endpoint
SESSIONS = {"77aa88bb-0000-4000-8000-000000000000": {"peerConnectionEstablished": False}}


def stream_token(**over) -> str:
    n = int(time.time())
    body = {"aud": ME, "act": "live", "cam": "LOUNGE", "iat": n, "exp": n + 60,
            "jti": secrets.token_hex(8), "sub": "u-42", **over}
    p1 = base64.urlsafe_b64encode(json.dumps(body).encode()).rstrip(b"=").decode()
    return p1 + "." + hmac.new(DEVICE_KEY.encode(), p1.encode(), hashlib.sha256).hexdigest()


hook = {"action": "read", "protocol": "webrtc", "path": f"{EDGE}/LOUNGE", "ip": "127.0.0.1",
        "id": "77aa88bb-0000-4000-8000-000000000000"}
tok = stream_token()
check("a valid token: let in, followed, named by its sub, sent as a header",
      ca.media_decision({**hook, "query": f"jwt={tok}"}) is True
      and wait(lambda: [(x["viewer"], x["camera"], x["token_in"]) for x in v.watching()]
               == [("u-42", "LOUNGE", "header")]))
check("the same token again: 'repeat refused (this token was used already)' — and the log says whose it was",
      ca.media_decision({**hook, "id": "77aa88bc-0000-4000-8000-000000000000", "query": f"jwt={tok}"}) is False
      and lines()[-1]["reason"] == ca.REPEATED and lines()[-1]["viewer"] == "u-42"
      and lines()[-1]["session"] == "77aa88bc")
check("a token for another camera: refused, its viewer named",
      ca.media_decision({**hook, "query": f"access_token={stream_token(cam='KITCHEN')}"}) is False
      and lines()[-1]["reason"] == "for another camera" and lines()[-1]["viewer"] == "u-42"
      and lines()[-1]["token_in"] == "link")
forged = stream_token()[:-4] + "0000"
check("a token not sealed with this device's key names nobody",
      ca.media_decision({**hook, "query": f"jwt={forged}"}) is False
      and lines()[-1]["reason"] == "signature does not match" and lines()[-1]["viewer"] is None)
check("no token at all: refused, nobody named",
      ca.media_decision({**hook, "query": ""}) is False
      and lines()[-1]["reason"] == "no access token" and lines()[-1]["viewer"] is None
      and lines()[-1]["token_in"] is None)
before = len(lines())
check("the device's own readers (RTSP) and API are not viewers: nothing written",
      ca.media_decision({"action": "read", "protocol": "rtsp", "path": "LOUNGE"}) is True
      and ca.media_decision({"action": "api"}) is True and len(lines()) == before)

print("\n4. the endpoints")
r1 = lr.read_log("viewers", limit=50)
check("the viewer log: the viewings open now first, then the log, newest first",
      r1["entries"][0]["event"] == "watching" and r1["entries"][1]["reason"] == "no access token"
      and len(r1["entries"]) == 1 + len(lines()), [e.get("event") for e in r1["entries"][:3]])
same = lr.read_log("viewers", limit=50, since=r1["version"])
check("`since`: unchanged while nothing moved", same.get("unchanged") is True)
v.revision += 1
check("...and changed when the open viewings did", "unchanged" not in lr.read_log("viewers", since=r1["version"]))
check("limit counts the open viewings too", len(lr.read_log("viewers", limit=2)["entries"]) == 2)
v.stop()
MTX_LOG.write_text("\n".join(LINES) + "\n", encoding="utf-8")
raw = lr.read_log("mediamtx", limit=5)
check("the video server's log, as its own lines (as before)",
      raw["entries"][0] == {"line": LINES[-1]} and "plain" not in raw)
p = lr.read_log("mediamtx", limit=50, plain=True)
check("...and as plain events (plain=1), its viewers named from the viewer log",
      p["plain"] is True and p["lines"] == len(LINES) and p["events"]
      and all(set(e) >= {"ts", "kind", "level", "text", "raw", "now"} for e in p["events"]))

print("\n5. mediamtx.log is kept, not deleted")
big = _TMP / "rot" / "mediamtx.log"
big.parent.mkdir()
writer = open(big, "ab")                       # MediaMTX's output, as the supervisor opens it
writer.write(b"A" * (5 * 1024 * 1024))
writer.flush()
check("under 5 MB nothing happens", not mediamtx_supervisor.rotate_log(big.with_name("none.log")))
check("past 5 MB: copied to .1, emptied", mediamtx_supervisor.rotate_log(big)
      and big.with_name("mediamtx.log.1").stat().st_size == 5 * 1024 * 1024 and big.stat().st_size == 0)
writer.write(b"next line\n")
writer.flush()
check("MediaMTX writes on at the START of the emptied file (append mode) — no hole of zeros",
      big.read_bytes() == b"next line\n")
writer.write(b"B" * (5 * 1024 * 1024))
writer.flush()
mediamtx_supervisor.rotate_log(big)
check("the next rotation moves .1 to .2; at most two old copies",
      big.with_name("mediamtx.log.2").read_bytes()[:1] == b"A"
      and big.with_name("mediamtx.log.1").read_bytes().startswith(b"next line\n")
      and not big.with_name("mediamtx.log.3").exists())
writer.close()
src = (ROOT / "edge/livestream/mediamtx_supervisor.py").read_text(encoding="utf-8")
check("the supervisor rotates at start and once a minute, never deletes",
      "rotate_log(self._log_file)" in src and src.count("rotate_log(self._log_file)") == 2
      and ".unlink()" not in src.split("def _spawn")[1].split("def _outage")[0])

print()
if FAILURES:
    print(f"{len(FAILURES)} check(s) FAILED:")
    for f in FAILURES:
        print(f"  - {f}")
    sys.exit(1)
print("All live viewer and plain video log checks passed.")
