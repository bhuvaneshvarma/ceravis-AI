from __future__ import annotations

import re
import secrets
import threading
import time
from dataclasses import dataclass, field

from common.clock import now_iso
from common.logbook import Logbook, log_dir
from config.settings import settings

IDLE_SECS = 5 * 60
MAX_SECS = 4 * 60 * 60
MAX_OPEN = 32
LOG_NAME = "playback.jsonl"
_SWEEP_SECS = 30.0

_KEY = re.compile(r"[A-Za-z0-9_-]{43}")
KEY_IN_PATH = re.compile(r"(/session/)[^/?#\s\"']+")


def hide_key(text: str) -> str:
    return KEY_IN_PATH.sub(r"\1(hidden)", text) if "/session/" in text else text


@dataclass
class Session:
    camera_id: str
    camera: str
    viewer: str | None
    how: str
    started_at: str = field(default_factory=now_iso)
    opened: float = field(default_factory=time.monotonic)
    last: float = field(default_factory=time.monotonic)
    pieces: int = 0
    sent: int = 0
    reads: int = 0
    missing: int = 0
    request: dict | None = None
    response: dict | None = None


class PlaybackSessions:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._open: dict[str, Session] = {}
        self._thread: threading.Thread | None = None
        self._book: Logbook | None = None
        self.revision = 0

    def _log(self) -> Logbook:
        if self._book is None:
            self._book = Logbook(log_dir(settings.data_path) / LOG_NAME,
                                 max_bytes=2 * 1024 * 1024, backups=3)
        return self._book

    def open(self, camera_id: str, camera: str, viewer: str | None, how: str,
             request: dict | None = None, response: dict | None = None) -> str:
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
        with self._lock:
            session.reads += 1

    def missed(self, session: Session) -> None:
        with self._lock:
            session.missing += 1
            self.revision += 1

    def refused(self, camera: str, why: str, viewer: str | None = None, *, stage: str = "opening",
                request: dict | None = None, response: dict | None = None,
                event: str = "refused") -> None:
        line = {"event": event, "stage": stage, "camera": camera, "viewer": viewer, "reason": why}
        if request:
            line["request"] = request
        if response:
            line["response"] = response
        with self._lock:
            self.revision += 1
        self._log().write(line)

    @staticmethod
    def _why_ended(session: Session, now: float) -> str | None:
        if now - session.opened >= MAX_SECS:
            return f"its {MAX_SECS // 3600}-hour limit"
        if now - session.last >= IDLE_SECS:
            return f"unused for {IDLE_SECS // 60} minutes"
        return None

    def _follow(self) -> None:
        while True:
            time.sleep(_SWEEP_SECS)
            now = time.monotonic()
            with self._lock:
                gone = [(k, why) for k, s in self._open.items() if (why := self._why_ended(s, now))]
                ended = [(self._open.pop(k), why) for k, why in gone]
                self.revision += len(ended)
                done = not self._open
                if done:
                    self._thread = None
            for session, why in ended:
                self._write(session, why)
            if done:
                return

    def stop(self, why: str = "the CERAVIS app stopped") -> None:
        with self._lock:
            sessions, self._open = list(self._open.values()), {}
            self.revision += 1
        for session in sessions:
            self._write(session, why)

    def playing(self) -> list[dict]:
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
