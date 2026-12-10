from __future__ import annotations

"""
Recorded-video playback sessions (3A, owner 2026-12-09).

A playback is not one request: the player re-reads the playlist every few
seconds for as long as it is open (the playlist never ends, so new footage
appears by itself) and fetches a piece of video every few seconds. A ticket —
act "playback", one camera, a minute, used ONCE — can only open it. So the
ticket opens ONE session here, and the session's own key carries the rest:

    GET …/{camera}/playback.m3u8?access_token=<ticket>
        -> a one-line pointer playlist:   session/<key>/playback.m3u8
    GET …/{camera}/session/<key>/playback.m3u8         the pieces, re-read
    GET …/{camera}/session/<key>/segment/<file>        each piece

The key is in the PATH, so every HLS player — AVPlayer and Safari too, which
cannot add a header — carries it on each relative link by itself, and no link
carries the edge_id or the ticket. It opens that one camera's playlist and
pieces, nothing else (not live, not PTZ, not another camera), until it is
unused for IDLE_SECS, or MAX_SECS after it opened, or the service restarts
(sessions live in memory only). The player then gets 401 and the app asks the
app server for a fresh ticket — the same rule as a live reconnect.

Every playback is written to <data>/logs/playback.jsonl when it ends: who (the
ticket's `sub`, `console` for this device's own console), which camera, how
long, how many pieces. Personal data: on the device only, set apart with the
care recipient's other logs when they are removed. The key is never written
anywhere (hide_key). Writing never raises.
"""

import re
import secrets
import threading
import time
from dataclasses import dataclass, field

from common.clock import now_iso
from common.logbook import Logbook, log_dir
from config.settings import settings

IDLE_SECS = 5 * 60            # no request this long: the viewer has gone
MAX_SECS = 4 * 60 * 60        # a session's longest life, used or not
MAX_OPEN = 32                 # more at once: the longest-unused one is closed
LOG_NAME = "playback.jsonl"
_SWEEP_SECS = 30.0

_KEY = re.compile(r"[A-Za-z0-9_-]{43}")            # secrets.token_urlsafe(32)
KEY_IN_PATH = re.compile(r"(/session/)[^/?#\s\"']+")


def hide_key(text: str) -> str:
    """A path (or a log line) with any session key replaced by "(hidden)"."""
    return KEY_IN_PATH.sub(r"\1(hidden)", text) if "/session/" in text else text


@dataclass
class Session:
    camera_id: str
    camera: str                       # as the request named it, for the log
    viewer: str | None
    how: str                          # token | session (the device's own console)
    started_at: str = field(default_factory=now_iso)
    opened: float = field(default_factory=time.monotonic)
    last: float = field(default_factory=time.monotonic)
    pieces: int = 0
    sent: int = 0
    reads: int = 0                    # session playlist reads (the player's re-reads)
    missing: int = 0                  # pieces asked for that were gone (aged out) or bad names
    request: dict | None = None       # the opening call, as request_facts() wrote it
    response: dict | None = None      # what the opening answered


class PlaybackSessions:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._open: dict[str, Session] = {}
        self._thread: threading.Thread | None = None
        self._book: Logbook | None = None
        self.revision = 0             # bumped on every change: the monitor redraws on it

    def _log(self) -> Logbook:
        if self._book is None:
            self._book = Logbook(log_dir(settings.data_path) / LOG_NAME,
                                 max_bytes=2 * 1024 * 1024, backups=3)
        return self._book

    # ---- opening, finding, serving ------------------------------------------
    def open(self, camera_id: str, camera: str, viewer: str | None, how: str,
             request: dict | None = None, response: dict | None = None) -> str:
        """A session for one camera, after its ticket (or the console's sign-in)
        was accepted: its key, to put in the pointer playlist. `request` and
        `response` describe the opening call for the log (never the key)."""
        key = secrets.token_urlsafe(32)
        ended = []
        with self._lock:
            if len(self._open) >= MAX_OPEN:
                oldest = min(self._open, key=lambda k: self._open[k].last)
                ended.append((self._open.pop(oldest), "too many playbacks open: the longest unused closed"))
            self._open[key] = Session(camera_id, camera, viewer, how,
                                      request=request, response=response)
            self.revision += 1
            if self._thread is None:
                self._thread = threading.Thread(target=self._follow, daemon=True,
                                                name="playback-sessions")
                self._thread.start()
        for session, how_ended in ended:
            self._write(session, how_ended)
        return key

    def find(self, key: str, camera_id: str) -> Session | None:
        """The open session this key names, for this camera — None when the key
        is malformed, unknown, ended, or for another camera. A hit counts as use."""
        if not _KEY.fullmatch(key or ""):
            return None
        now = time.monotonic()
        ended = None
        with self._lock:
            session = self._open.get(key)
            if session is None:
                return None
            why = self._why_ended(session, now)
            if why:
                ended = (self._open.pop(key), why)
                self.revision += 1
            elif session.camera_id != camera_id:
                return None
            else:
                session.last = now
                return session
        self._write(*ended)
        return None

    def served(self, session: Session, nbytes: int) -> None:
        with self._lock:
            session.pieces += 1
            session.sent += max(0, int(nbytes))
            self.revision += 1

    def read(self, session: Session) -> None:
        """The player re-read the session's playlist."""
        with self._lock:
            session.reads += 1

    def missed(self, session: Session) -> None:
        """A piece the player asked for was not there (aged out, or a bad name)."""
        with self._lock:
            session.missing += 1
            self.revision += 1

    def refused(self, camera: str, why: str, viewer: str | None = None, *, stage: str = "opening",
                request: dict | None = None, response: dict | None = None,
                event: str = "refused") -> None:
        """A call that was turned away, written at once: at the opening (no
        ticket, a bad or used one — "refused"; no such camera, no footage, a
        wrong edge_id — "failed"), or on a session address whose key opens
        nothing ("refused", stage "session"). The request and the answer as
        request_facts() describe them — never a key or a ticket."""
        line = {"event": event, "stage": stage, "camera": camera, "viewer": viewer, "reason": why}
        if request:
            line["request"] = request
        if response:
            line["response"] = response
        with self._lock:
            self.revision += 1
        self._log().write(line)

    # ---- ending ---------------------------------------------------------------
    @staticmethod
    def _why_ended(session: Session, now: float) -> str | None:
        if now - session.opened >= MAX_SECS:
            return f"its {MAX_SECS // 3600}-hour limit"
        if now - session.last >= IDLE_SECS:
            return f"unused for {IDLE_SECS // 60} minutes"
        return None

    def _follow(self) -> None:
        """While any session is open: end the ones past their time, so each
        playback is written soon after it ends, not at the next request."""
        while True:
            time.sleep(_SWEEP_SECS)
            now = time.monotonic()
            with self._lock:
                gone = [(k, why) for k, s in self._open.items() if (why := self._why_ended(s, now))]
                ended = [(self._open.pop(k), why) for k, why in gone]
                self.revision += len(ended)
                done = not self._open
                if done:
                    self._thread = None         # the next playback starts a new follower
            for session, why in ended:
                self._write(session, why)
            if done:
                return

    def stop(self, why: str = "the CERAVIS app stopped") -> None:
        """The app is stopping: every open playback is written now (its key dies
        with the process, so the player gets 401 and asks a fresh ticket)."""
        with self._lock:
            sessions, self._open = list(self._open.values()), {}
            self.revision += 1
        for session in sessions:
            self._write(session, why)

    def playing(self) -> list[dict]:
        """The playbacks open now, newest first, shaped like the log's lines
        (event "playing") — never their keys."""
        now = time.monotonic()
        with self._lock:
            open_ = sorted(self._open.values(), key=lambda s: s.opened, reverse=True)
            return [{"event": "playing", "ts": s.started_at, "camera": s.camera, "viewer": s.viewer,
                     "via": s.how, "started_at": s.started_at,
                     "watched_secs": round(max(0.0, s.last - s.opened), 1),
                     "idle_secs": round(now - s.last), "pieces": s.pieces,
                     "sent_mb": round(s.sent / 1e6, 2), "reads": s.reads, "missing": s.missing,
                     **({"request": s.request} if s.request else {}),
                     **({"response": s.response} if s.response else {})} for s in open_]

    def open_count(self) -> int:
        with self._lock:
            return len(self._open)

    def _write(self, session: Session, ended: str) -> None:
        line = {
            "event": "played", "camera": session.camera, "viewer": session.viewer,
            "via": session.how, "started_at": session.started_at, "ended_at": now_iso(),
            "watched_secs": round(max(0.0, session.last - session.opened), 1),
            "pieces": session.pieces, "sent_mb": round(session.sent / 1e6, 2),
            "reads": session.reads, "missing": session.missing, "ended": ended}
        if session.request:
            line["request"] = session.request
        if session.response:
            line["response"] = session.response
        self._log().write(line)


sessions = PlaybackSessions()
