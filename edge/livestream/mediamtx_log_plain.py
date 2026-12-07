from __future__ import annotations

"""
The video server's log in plain words: one line per HAPPENING, not one per
packet (owner, 2026-12-07).

MediaMTX's own log (data/mediamtx.log) stays the one record. This only reads
it, so nothing new is written. It turns the lines into events:

    camera     a camera dropped and came back, or is still away, and why: its
               data arrived scrambled (Wi-Fi), it could not be reached
               (unplugged, off, off the Wi-Fi), it went silent, or it refused
               the password. Quick drops of one camera for one reason are ONE
               event ("dropped 14 times, each time back within 6 s").
    viewer     one live viewing: the room, from when to when, over which
               network (the hotspot, the home network, the internet — never an
               address), how it ended. The viewer is named when the edge let
               them in (livestream.viewers, matched by MediaMTX's session number).
    refused    viewing attempts turned away, grouped, and why when the edge knew
    offline    attempts to watch a camera that was not streaming, grouped
    slow       a reader on this device too slow for the stream (a viewer's slow
               connection is told on its viewing)
    recording  one recording, start to stop
    server     the video server started or stopped
    other      any line not understood, as it is — never hidden

What is routine is counted, not shown: the device's own readers coming and going,
the audio converter's restarts and output, settings reloads, and camera notes.
Rooms are named by their room, never by the edge_id. Each event keeps its raw
lines, one click away — they too without the edge_id (`without_edge_id`).
"""

import ipaddress
import re
from collections import Counter
from datetime import datetime

from alerts.alert_format import duration, place
from common.clock import local_tz
from common.hotspot import ADDRESS as HOTSPOT_ADDRESS

_LINE = re.compile(r"^(\d{4})/(\d\d)/(\d\d) (\d\d):(\d\d):(\d\d) (INF|WAR|ERR|DEB) (.*)$")
_PATH = re.compile(r"^\[path ([^\]]+)\] (.*)$")
_WEBRTC = re.compile(r"^\[WebRTC\] \[session ([0-9a-f]+)\] (.*)$")
_RTSP = re.compile(r"^\[RTSP\] \[(?:session|conn) ([^\]]+)\] (.*)$")
_PAGE_REFUSED = re.compile(r"^\[WebRTC\] connection \S+ failed to authenticate")
_READING = re.compile(r"is reading from path '([^']+)'")
_PUBLISHING = re.compile(r"publishing to path '([^']+)'")
_CANDIDATE = re.compile(r"remote candidate: (\S+)")
_EDGE_PREFIX = re.compile(r"(?<=[\['\s/])[A-Za-z0-9_-]{16,}/")    # '<edge_id>/LOUNGE' -> 'LOUNGE'
_HOTSPOT = ipaddress.ip_network(f"{HOTSPOT_ADDRESS}/24", strict=False)

BLIP_SECS = 60              # a camera back within this was a quick drop ...
MERGE_GAP_SECS = 15 * 60    # ... merged with the next one this close: same camera, same cause
BURST_GAP_SECS = 120        # refused / offline / slow lines this close together: one event
_RAW_KEPT = 8

# What made a camera drop, from MediaMTX's words: the first match wins.
_CAUSES = (
    (re.compile(r"dial tcp|no route to host|connection refused|network is unreachable|host is down", re.I),
     "unreachable", "could not be reached (unplugged, switched off or off the Wi-Fi)"),
    (re.compile(r"\b40[13]\b|unauthori[sz]ed|authentication", re.I),
     "password", "it refused the device's sign-in (camera password changed?)"),
    (re.compile(r"buffer length exceeds|invalid|malformed|unexpected|empty method|wrong SSRC|"
                r"insufficient|bad ", re.I),
     "scrambled", "its data arrived scrambled (weak Wi-Fi?)"),
    (re.compile(r"timeout|timed out|EOF|reset by peer|broken pipe", re.I),
     "silent", "it went silent (stopped sending)"),
)
_WHERE = {"internet": "over the internet", "internet (relayed)": "over the internet (relayed)",
          "hotspot": "on the device's hotspot", "home network": "on the home network",
          "local network": "on a local network"}


def room(path: str) -> str:
    """'<edge_id>/LIVING_ROOM', 'LIVING_ROOM-aac', 'LIVING_ROOM-ai' -> 'LIVING_ROOM'."""
    name = path.rsplit("/", 1)[-1]
    for suffix in ("-aac", "-ai"):
        if name.endswith(suffix):
            return name[: -len(suffix)]
    return name


def network(candidate: str | None) -> str | None:
    """Where a viewer is, from MediaMTX's 'srflx/udp/1.2.3.4/5678' — never the address."""
    kind, _, rest = (candidate or "").partition("/")
    if kind in ("srflx", "prflx"):
        return "internet"
    if kind == "relay":
        return "internet (relayed)"
    if kind != "host":
        return None
    parts = rest.split("/")
    try:
        ip = ipaddress.ip_address(parts[1] if len(parts) > 1 else "")
    except ValueError:
        return "local network"                       # a browser's name.local
    if ip in _HOTSPOT:
        return "hotspot"
    return "home network" if ip.is_private else "internet"


def closed_words(reason: str) -> str:
    """How MediaMTX ended a viewing, in plain words."""
    r = reason.lower()
    if "authentication failed" in r:
        return "refused: no valid access token"
    if "no one is publishing" in r:
        return "the camera was not streaming"
    if r == "terminated":
        return "closed by the viewer's app"
    if "peer connection closed" in r:
        return "the viewer left, or their connection dropped"
    if "deadline exceeded" in r or "timeout" in r:
        return "could not connect: the network blocked the video"
    return _clip(reason)


def span(secs: float) -> str:
    """'5 s', '3 min 18 s', '1 h 4 min'."""
    secs = max(0, int(round(secs)))
    if secs < 60:
        return f"{secs} s"
    if secs < 3600:
        mins, rest = divmod(secs, 60)
        return f"{mins} min {rest} s" if rest else f"{mins} min"
    return duration(secs)


def without_edge_id(line: str) -> str:
    """A line as the screens show it: the edge_id (an address, never shown on a
    screen) taken out of its camera paths — '<edge_id>/LOUNGE' reads 'LOUNGE'."""
    return _EDGE_PREFIX.sub("", line)


def _clip(text: str, size: int = 160) -> str:
    """Printable, at most `size` characters."""
    text = re.sub(r"[^\x20-\x7e]+", "…", text).strip()
    return text if len(text) <= size else text[: size - 1] + "…"


def _cause(message: str) -> tuple[str, str]:
    for pattern, key, words in _CAUSES:
        if pattern.search(message):
            return key, words
    return "other", f"it failed: {_clip(message, 90)}"


def _viewer_words(viewer: str | None) -> str:
    if not viewer:
        return "a viewer"
    return "this device's console" if viewer == "console" else f"viewer {viewer}"


class _Reader:
    """Reads lines oldest first and keeps what is still open (a camera away, a
    viewing, a recording) until the line that ends it."""

    def __init__(self, notes: dict) -> None:
        self.notes = notes              # MediaMTX session (8 hex) -> livestream.viewers entry
        self.events: list[dict] = []
        self.routine: Counter = Counter()
        self.down: dict[tuple, dict] = {}       # (room, role) -> a camera away now
        self.blip: dict[tuple, dict] = {}       # (room, role) -> its last quick drop
        self.recording: dict[str, dict] = {}    # room -> a recording now
        self.sessions: dict[str, dict] = {}     # WebRTC session -> what is known so far
        self.readers: dict[str, str] = {}       # RTSP session -> the room it reads
        self.bursts: dict[tuple, dict] = {}
        self.lines = 0
        self.first = self.last = None

    def _new(self, kind: str, when: datetime, line: str | None, **fields) -> dict:
        event = {"kind": kind, "start": when, "end": None, "raw": [], **fields}
        if line:
            event["raw"].append(line)
        self.events.append(event)
        return event

    @staticmethod
    def _raw(event: dict, *lines: str) -> None:
        for line in lines:
            if len(event["raw"]) < _RAW_KEPT:
                event["raw"].append(line)
            else:
                event["more_lines"] = event.get("more_lines", 0) + 1

    def feed(self, line: str) -> None:
        self.lines += 1
        m = _LINE.match(line)
        if not m:                       # FFmpeg's own output, "Last message repeated", cut bytes
            self.routine["audio converter output and camera notes"] += 1
            return
        when = datetime(*map(int, m.groups()[:6]), tzinfo=local_tz())
        self.first = self.first or when
        self.last = when
        level, body = m.group(7), m.group(8)
        if not (self._path(when, level, body, line) or self._viewer(when, body, line)
                or self._reader(when, body, line) or self._server(when, body, line)):
            self._new("other", when, line, level={"ERR": "error", "WAR": "warn"}.get(level, "info"),
                      text=_clip(body))

    # ---- cameras and recordings ([path …]) --------------------------------
    def _path(self, when: datetime, level: str, body: str, line: str) -> bool:
        m = _PATH.match(body)
        if not m:
            return False
        path, rest = m.groups()
        where = room(path)
        role = "ai" if path.endswith("-ai") else "camera"
        if rest.startswith("[RTSP source] "):
            message = rest[len("[RTSP source] "):]
            if message.startswith("ready"):
                self._camera_back(when, (where, role), line)
            elif level in ("ERR", "WAR"):
                self._camera_down(when, (where, role), message, line)
            else:
                self.routine["camera connections"] += 1
        elif rest.startswith("[recorder] recording stopped"):
            event = self.recording.pop(where, None)
            if event:
                event["end"] = when
                self._raw(event, line)
            else:
                self.routine["recorder notes"] += 1
        elif rest.startswith("[recorder] recording"):
            self.recording[where] = self._new("recording", when, line, room=where)
        elif "runOn" in rest:
            self.routine["the audio converter restarting"] += 1
        else:
            return False
        return True

    def _camera_down(self, when: datetime, key: tuple, message: str, line: str) -> None:
        event = self.down.get(key)
        cause, words = _cause(message)
        if event:
            event["attempts"] += 1
            if cause != event["cause"]:
                event["then"] = words           # why it cannot come back, when not why it dropped
            self._raw(event, line)
            return
        self.down[key] = self._new("camera", when, line, room=key[0], role=key[1],
                                   cause=cause, words=words, attempts=1, drops=1)

    def _camera_back(self, when: datetime, key: tuple, line: str) -> None:
        event = self.down.pop(key, None)
        if event is None:               # an on-demand stream starting, or the first connection
            self.routine["camera connections"] += 1
            return
        event["end"] = when
        self._raw(event, line)
        secs = (when - event["start"]).total_seconds()
        event["longest"] = event["down_secs"] = secs
        if secs >= BLIP_SECS:
            self.blip.pop(key, None)
            return
        last = self.blip.get(key)
        if (last and last["cause"] == event["cause"]
                and (event["start"] - last["end"]).total_seconds() <= MERGE_GAP_SECS):
            last.update(end=when, drops=last["drops"] + 1, attempts=last["attempts"] + event["attempts"],
                        longest=max(last["longest"], secs), down_secs=last["down_secs"] + secs)
            self._raw(last, *event["raw"])
            event["merged"] = True
            return
        self.blip[key] = event

    # ---- live viewers ([WebRTC] …) ------------------------------------------
    def _viewer(self, when: datetime, body: str, line: str) -> bool:
        m = _WEBRTC.match(body)
        if not m:
            if _PAGE_REFUSED.match(body):          # the video server's own player page, no token
                self._burst("refused", when, line, None)
                return True
            return False
        sid, message = m.groups()
        if message.startswith("created by"):
            self.sessions[sid] = {"start": when, "raw": [line]}
            return True
        known = self.sessions.setdefault(sid, {"start": when, "raw": [], "partial": True})
        if len(known["raw"]) < _RAW_KEPT:
            known["raw"].append(line)
        if message.startswith("peer connection established"):
            c = _CANDIDATE.search(message)
            known["network"] = network(c.group(1)) if c else None
        elif message.startswith("is reading from path"):
            r = _READING.search(message)
            known["room"] = room(r.group(1)) if r else None
            known["event"] = self._viewing(sid, known)
        elif "write queue is full" in message:
            known["skipped"] = known.get("skipped", 0) + 1
        elif message.startswith("closed: "):
            self.sessions.pop(sid, None)
            reason = message[len("closed: "):]
            if "authentication failed" in reason:
                self._burst("refused", when, known["raw"], sid)
            elif "no one is publishing" in reason:
                p = _PUBLISHING.search(reason)
                self._burst("offline", when, known["raw"], sid, room(p.group(1)) if p else None)
            else:
                event = known.get("event") or self._viewing(sid, known)
                event.update(end=when, closed=closed_words(reason), network=known.get("network"),
                             skipped=known.get("skipped", 0))
        else:
            self.routine["viewer connection details"] += 1
        return True

    def _viewing(self, sid: str, known: dict) -> dict:
        note = self.notes.get(sid) or {}
        return self._new("viewer", known["start"], None, raw=known["raw"], session=sid,
                         room=known.get("room") or note.get("camera"),
                         network=known.get("network"), viewer=note.get("viewer"),
                         watched="room" in known or bool(known.get("partial")))

    def _burst(self, kind: str, when: datetime, lines, sid: str | None, where: str | None = None) -> None:
        note = (self.notes.get(sid) or {}) if sid else {}
        where = where or note.get("camera")
        key = (kind,) if kind == "refused" else (kind, where)
        event = self.bursts.get(key)
        if event is None or (when - event["end"]).total_seconds() > BURST_GAP_SECS:
            event = self._new(kind, when, None, room=where, count=0, rooms=Counter(),
                              reasons=Counter(), viewers=Counter())
            self.bursts[key] = event
        event["count"] += 1
        event["end"] = when
        if where:
            event["rooms"][where] += 1
        if note.get("reason"):
            event["reasons"][note["reason"]] += 1
        if note.get("viewer"):
            event["viewers"][note["viewer"]] += 1
        self._raw(event, *([lines] if isinstance(lines, str) else lines))

    # ---- the device's own readers ([RTSP] …) and the server itself -----------
    def _reader(self, when: datetime, body: str, line: str) -> bool:
        m = _RTSP.match(body)
        if not m:
            return False
        sid, message = m.groups()
        r = _READING.search(message)
        if r:
            self.readers[sid] = room(r.group(1))
        if "write queue is full" in message:
            self._burst("slow", when, line, None, self.readers.get(sid))
            return True
        if message.startswith(("destroyed", "closed")):
            self.readers.pop(sid, None)
        self.routine["the device's own readers (AI, recorder, snapshots)"] += 1
        return True

    def _server(self, when: datetime, body: str, line: str) -> bool:
        if body.startswith("MediaMTX v"):
            self._restarted(when)
            self._new("server", when, line, level="info", text=f"Video server started ({_clip(body, 40)})")
        elif "shutting down" in body:
            self._new("server", when, line, level="info", text="Video server stopping")
        elif ("listener opened" in body or "listener is closing" in body
              or body.startswith(("configuration loaded", "waiting for running hooks"))):
            self.routine["video server starting and stopping"] += 1
        elif body.startswith("reloading configuration"):
            self.routine["settings reloaded (recording follows people)"] += 1
        elif body.startswith("[API]"):
            self.routine["the app's questions to the video server"] += 1
        else:
            return False
        return True

    def _restarted(self, when: datetime) -> None:
        """A new MediaMTX: whatever the old one had open ended with it."""
        for event in list(self.down.values()) + list(self.recording.values()):
            event["end"] = when
            event["restart"] = True
        for known in self.sessions.values():
            if known.get("event"):
                known["event"].update(end=when, closed="the video server restarted")
        self.down.clear()
        self.recording.clear()
        self.sessions.clear()

    # ---- the result -----------------------------------------------------------
    def result(self, limit: int) -> dict:
        shown = [e for e in self.events if not e.get("merged")
                 and not (e["kind"] == "viewer" and not e["watched"] and e["end"] is None)]
        out = [_render(e) for e in shown]
        out.sort(key=lambda e: (e["now"], e["ts"]), reverse=True)      # what is happening now first
        out = out[: max(1, limit)]
        return {"events": out,
                "routine": dict(self.routine.most_common()),
                "lines": self.lines,
                "from": self.first.isoformat() if self.first else None,
                "to": self.last.isoformat() if self.last else None,
                "kinds": dict(Counter(e["kind"] for e in out)),
                "problems": sum(e["level"] in ("warn", "error") for e in out)}


def _render(e: dict) -> dict:
    """An event as the monitor shows it: its sentence, its level, how long."""
    kind, end = e["kind"], e["end"]
    secs = (end - e["start"]).total_seconds() if end else None
    where = place(e.get("room")) if e.get("room") else ""
    level, text = e.get("level", "info"), e.get("text", "")
    if kind == "camera":
        who = f"{where} camera" + (" (the AI's stream)" if e["role"] == "ai" else "")
        tries = f" ({e['attempts']} attempts)" if e["attempts"] > 1 else ""
        e["words"] += f", then {e['then']}" if e.get("then") else ""
        if end is None:
            level = "error"
            text = f"{who} is away — {e['words']}; since {e['start']:%H:%M:%S}, still trying{tries}"
        elif e.get("restart"):
            level, text = "warn", f"{who} was away — {e['words']}; until the video server restarted{tries}"
        elif e["drops"] > 1:
            level = "warn"
            text = (f"{who} dropped {e['drops']} times — {e['words']}; each time back within "
                    f"{span(e['longest'])} ({span(e['down_secs'])} away in all)")
        else:
            level = "warn" if e["down_secs"] < BLIP_SECS else "error"
            text = f"{who} dropped — {e['words']}; back after {span(e['down_secs'])}{tries}"
    elif kind == "viewer":
        who, net = _viewer_words(e.get("viewer")), _WHERE.get(e.get("network") or "", "")
        detail = ", ".join(x for x in (who, net) if x)
        if not e["watched"]:
            level, text = "warn", f"{who.capitalize()} could not start {where or 'live video'} — {e.get('closed')}"
        elif end is None:
            level, text = "ok", f"{where} being watched now — {detail}"
        else:
            level, text = "ok", f"{where} watched for {span(secs)} — {detail} · ended: {e.get('closed')}"
            if e.get("skipped"):
                level = "warn"
                text += f" · picture skipped {e['skipped']}× (connection too slow)"
    elif kind == "refused":
        reasons = ", ".join(r for r, _ in e["reasons"].most_common()) or "no valid access token"
        rooms = ", ".join(place(r) for r, _ in e["rooms"].most_common())
        level = "warn"
        text = (f"{e['count']} viewing attempt{'s' if e['count'] > 1 else ''} refused — {reasons}"
                + (f" · {rooms}" if rooms else ""))
    elif kind == "offline":
        level = "warn"
        text = (f"{e['count']} attempt{'s' if e['count'] > 1 else ''} to watch {where or 'a camera'} "
                f"while its camera was not streaming")
    elif kind == "slow":
        level = "warn"
        text = (f"A reader on this device fell behind on {where or 'a camera'} (the AI or the "
                f"recorder) — picture skipped {e['count']}×")
    elif kind == "recording":
        level = "info"
        text = f"Recording {where} now" if end is None else f"Recorded {where} for {span(secs)}"
        if e.get("restart"):
            text += " (until the video server restarted)"
    out = {"ts": e["start"].isoformat(), "until": end.isoformat() if end else None,
           "kind": kind, "level": level, "room": e.get("room"), "text": text,
           "secs": round(secs) if secs is not None else None,
           "now": end is None and kind in ("camera", "viewer", "recording"),
           "raw": e["raw"], "more_lines": e.get("more_lines", 0)}
    for key in ("session", "viewer", "network", "count"):
        if e.get(key) is not None:
            out[key] = e[key]
    if kind == "refused" and e["viewers"]:
        out["viewers"] = list(e["viewers"])
    return out


def translate(lines: list[str], limit: int = 120, notes: dict | None = None) -> dict:
    """Raw MediaMTX lines (oldest first) -> plain events, newest first, what is
    happening now on top. `notes`: livestream.viewers entries by session."""
    reader = _Reader(notes or {})
    for line in lines:
        if line.strip():
            reader.feed(without_edge_id(line.rstrip("\r\n")))
    return reader.result(limit)


def session_end(session: str, lines: list[str]) -> tuple[str, str] | None:
    """When and how the log says MediaMTX ended one viewing (its 8-hex number):
    (ISO time, plain words), or None when the log does not say."""
    mark = f"[WebRTC] [session {session}] closed: "
    for line in reversed(lines):
        at = line.find(mark)
        m = _LINE.match(line) if at >= 0 else None
        if m:
            when = datetime(*map(int, m.groups()[:6]), tzinfo=local_tz())
            return when.isoformat(), closed_words(line[at + len(mark):].strip())
    return None
