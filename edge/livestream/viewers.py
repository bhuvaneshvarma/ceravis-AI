from __future__ import annotations

"""
Who watched live video: one line per viewing in <data>/logs/viewers.jsonl.

MediaMTX asks the edge about every viewer (api/control_auth.media_decision),
and the token a viewer shows names them: `sub`, the app's user, or `console`
for this device's own signed-in console. Every answer is written here:

    watched   a viewer was let in. The line says which room, who, from when to
              when and for how long, over which network (the device's hotspot,
              the home network, the internet — never an address), whether the
              picture ever flowed (`connected`), how much was sent, and how the
              viewing ended.
    refused   a viewer was turned away, and why (no token, expired, already
              used, for another camera …). Who, when the token could be read.
              `page`: the video server's own player page was opened, not a
              stream (a browser then shows a sign-in box).

`session` is MediaMTX's own number for the viewing, the one its log prints
(`[WebRTC] [session 70c94bf7]`), so a line here leads straight to the video
server's account of it (livestream.mediamtx_log_plain).

The END of a viewing is MediaMTX's to know. While anyone watches, its session
list is read every few seconds on the device itself (a few hundred bytes), and
a viewing that has left it is written. With nobody watching, nothing is read.
How the viewing ended comes from the video server's log.

Personal data (the viewer's id): kept on the device only, never sent anywhere,
and set apart with the care recipient's other logs when they are removed
(maintenance.recipient_reset). Writing never raises.
"""

import json
import threading
import time
from datetime import datetime

from common.clock import now_iso
from common.logbook import Logbook, log_dir
from config.settings import settings
from livestream.mediamtx_log_plain import network, session_end

LOG_NAME = "viewers.jsonl"
POLL_SECS = 5.0
# MediaMTX lists a viewing from before it asks the edge about it until it ends,
# so one let in this long before the list was read and not in it has already
# ended (a camera that is not streaming ends it at once). The margin is safety.
_UNSEEN_SECS = 2.0
_SILENT_POLLS = 12          # MediaMTX not answering this many polls in a row (a minute): it stopped
_END_LINES = 4000           # how far back the video server's log is searched for how a viewing ended


def _who(claims: dict | None) -> str | None:
    sub = (claims or {}).get("sub")
    return str(sub)[:80] if sub not in (None, "") else None


class Viewers:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._open: dict[str, dict] = {}        # MediaMTX session id -> a viewing now
        self._thread: threading.Thread | None = None
        self._book: Logbook | None = None
        self.revision = 0                       # changes whenever watching() may answer differently

    def _log(self) -> Logbook:
        if self._book is None:
            self._book = Logbook(log_dir(settings.data_path) / LOG_NAME,
                                 max_bytes=2 * 1024 * 1024, backups=3)
        return self._book

    # ---- what media_decision tells -------------------------------------------
    def started(self, session_id: str | None, camera: str, claims: dict, token_in: str | None) -> None:
        """A viewer was let in: followed until MediaMTX ends the viewing."""
        if not session_id:                      # MediaMTX names every stream it asks about
            return
        entry = {"event": "watched", "camera": camera, "viewer": _who(claims),
                 "session": session_id[:8], "started_at": now_iso(), "token_in": token_in}
        with self._lock:
            self._open[session_id] = {"entry": entry, "t0": time.time(), "seen": False,
                                      "connected": False, "network": None, "sent": 0}
            self.revision += 1
            if self._thread is None:
                self._thread = threading.Thread(target=self._follow, daemon=True, name="live-viewers")
                self._thread.start()

    def refused(self, session_id: str | None, camera: str, why: str, claims: dict | None,
                token_in: str | None) -> None:
        """A viewer was turned away: written at once."""
        entry = {"event": "refused", "camera": camera, "viewer": _who(claims), "reason": why,
                 "session": (session_id or "")[:8] or None, "token_in": token_in}
        if not session_id:
            entry["page"] = True
        self._log().write(entry)

    # ---- following the viewings ---------------------------------------------
    def _follow(self) -> None:
        from livestream.mediamtx_client import webrtc_sessions
        silent = 0
        while True:
            time.sleep(POLL_SECS)
            asked = time.time()                 # a viewing let in after this is judged next time
            sessions = webrtc_sessions()
            ended = []
            with self._lock:
                if not self._open:
                    self._thread = None         # the next viewer starts a new follower
                    return
                silent = silent + 1 if sessions is None else 0
                for sid, view in list(self._open.items()):
                    item = (sessions or {}).get(sid)
                    if item:
                        view["seen"] = True
                        view["connected"] = view["connected"] or bool(item.get("peerConnectionEstablished"))
                        view["network"] = network(item.get("remoteCandidate")) or view["network"]
                        view["sent"] = int(item.get("bytesSent") or 0)
                    elif silent >= _SILENT_POLLS:
                        ended.append((self._open.pop(sid), "the video server stopped answering"))
                    elif sessions is not None and (view["seen"] or asked - view["t0"] >= _UNSEEN_SECS):
                        ended.append((self._open.pop(sid), None))
                self.revision += 1                  # the open viewings' figures moved on
            for view, how in ended:
                self._finish(view, how)

    def _finish(self, view: dict, how: str | None) -> None:
        """Write one viewing: its end and how it ended from the video server's
        log when it says, else now."""
        entry, ended_at, end = view["entry"], now_iso(), time.time()
        if how is None:
            from livestream.mediamtx_supervisor import log_path
            try:
                said = session_end(entry["session"], Logbook(log_path(), 0, 2).tail(_END_LINES))
                if said:
                    end, (ended_at, how) = datetime.fromisoformat(said[0]).timestamp(), said
            except ValueError:                  # a garbled log line: the end is now, the follower lives on
                pass
        self._log().write({**entry, "ts": ended_at, "ended_at": ended_at,
                           "watched_secs": round(max(0.0, end - view["t0"]), 1),
                           "connected": view["connected"], "network": view["network"],
                           "sent_mb": round(view["sent"] / 1e6, 2), "ended": how or "ended"})

    def stop(self, why: str = "the CERAVIS app stopped") -> None:
        """The app is stopping (MediaMTX with it): every viewing open is written now."""
        with self._lock:
            views, self._open = list(self._open.values()), {}
            self.revision += 1
        for view in views:
            self._finish(view, why)

    # ---- what the monitor reads -------------------------------------------------
    def watching(self, unconfirmed: bool = False) -> list[dict]:
        """The viewings open now, newest first, shaped like the log's lines —
        only those MediaMTX lists (one let in to a camera that is not streaming
        never is), unless `unconfirmed`."""
        now = time.time()
        with self._lock:
            views = sorted((v for v in self._open.values() if unconfirmed or v["seen"]),
                           key=lambda v: v["t0"], reverse=True)
            return [{**v["entry"], "event": "watching", "ts": v["entry"]["started_at"],
                     "watched_secs": round(now - v["t0"]), "connected": v["connected"],
                     "network": v["network"], "sent_mb": round(v["sent"] / 1e6, 2)} for v in views]

    def by_session(self, lines: int = 500) -> dict[str, dict]:
        """The recent lines and the open viewings, by MediaMTX session number —
        how the plain video log names its viewers."""
        out: dict[str, dict] = {}
        for row in self._log().tail(lines):
            try:
                entry = json.loads(row)
            except ValueError:
                continue
            if entry.get("session"):
                out[entry["session"]] = entry
        out.update({v["session"]: v for v in self.watching(unconfirmed=True) if v.get("session")})
        return out


viewers = Viewers()
