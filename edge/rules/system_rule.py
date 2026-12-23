from __future__ import annotations

import logging
import time
import uuid

from common import ai_switch, clock
from common.logbook import Logbook, log_dir
from config.camera_config import CameraConfig
from config.settings import settings
from ingestion import illumination
from rules.rule_context import RuleContext
from schemas.event import Event

_FRAME_FRESH_SECS = 10.0
_ANALYSIS_FRESH_SECS = 30.0
_MEASURE_EVERY_SECS = 5.0
AI = "__ai__"
LOG_NAME = "system.jsonl"

logger = logging.getLogger("system")


class SystemRule:
    def __init__(self, camera_config: CameraConfig | None = None) -> None:
        self._cams = camera_config or CameraConfig()
        self._since: dict[tuple[str, str], float] = {}
        self._raised: set[tuple[str, str]] = set()
        self._judged: dict[str, tuple[float, bool]] = {}
        self._book: Logbook | None = None

    def evaluate(self, ctx: RuleContext) -> list[Event]:
        if not settings.system_alerts_enabled:
            return []
        mono, now = time.monotonic(), clock.now()
        current = self._problems(ctx, mono, now)
        events: list[Event] = []
        for key, text in current.items():
            since = self._since.setdefault(key, mono)
            held = mono - since
            if key not in self._raised and held >= settings.system_blind_secs:
                self._raised.add(key)
                events.append(self._event("system_alert", key, text, now, held))
        for key in [k for k in self._since if k not in current]:
            del self._since[key]
            if key in self._raised:
                self._raised.discard(key)
                events.append(self._event("system_restored", key, _RESTORED[key[1]](self._room(key[0])),
                                          now, None))
        for ev in events:
            self._record(ev)
        return events

    def _record(self, ev: Event) -> None:
        raised = ev.event_type == "system_alert"
        (logger.warning if raised else logger.info)(
            "SYSTEM %s: %s", "problem" if raised else "back to normal", ev.detail)
        if self._book is None:
            self._book = Logbook(log_dir(settings.data_path) / LOG_NAME,
                                 max_bytes=1024 * 1024, backups=3)
        self._book.write({"ts": ev.timestamp, "state": "problem" if raised else "restored",
                          "camera": ev.camera_id or None, "text": ev.detail,
                          "held_secs": round(ev.duration_secs, 1) if ev.duration_secs else None})

    def _problems(self, ctx: RuleContext, mono: float, now) -> dict[tuple[str, str], str]:
        out: dict[tuple[str, str], str] = {}
        try:
            cameras = [c for c in self._cams.get_enabled()]
        except Exception:
            cameras = []
        delivering = False
        for cam in cameras:
            cid = cam.camera_id
            fd = ctx.frames.get(cid) if ctx.frames is not None else None
            fresh = fd is not None and (now - fd.timestamp).total_seconds() <= _FRAME_FRESH_SECS
            if not fresh:
                out[(cid, "offline")] = _TEXT["offline"](self._room(cid))
                continue
            delivering = True
            at, ok = self._judged.get(cid, (0.0, True))
            if mono - at >= _MEASURE_EVERY_SECS:
                ok = illumination.measure(fd.image)[0] is not None
                self._judged[cid] = (mono, ok)
            if not ok:
                out[(cid, "blank")] = _TEXT["blank"](self._room(cid))
        if not ai_switch.running():
            if (AI, "stalled") in self._since:
                out[(AI, "stalled")] = _TEXT["stalled"]("")
        elif delivering and ctx.detections is not None:
            results = ctx.detections.get_all().values()
            last = max((r.timestamp for r in results), default=None)
            if last is None or (now - last).total_seconds() > _ANALYSIS_FRESH_SECS:
                out[(AI, "stalled")] = _TEXT["stalled"]("")
        return out

    def _room(self, camera_id: str) -> str:
        try:
            cam = self._cams.get_by_id(camera_id)
        except Exception:
            cam = None
        return (cam.room_name or camera_id) if cam is not None else camera_id

    @staticmethod
    def _event(kind: str, key: tuple[str, str], text: str, now, held) -> Event:
        cam = "" if key[0] == AI else key[0]
        return Event(event_id=str(uuid.uuid4()), event_type=kind, camera_id=cam,
                     room_name="", timestamp=now.isoformat(), detail=text,
                     duration_secs=held)


_TEXT = {
    "offline": lambda room: f"the {room} camera sends no picture",
    "blank": lambda room: f"the {room} camera picture is blank or covered",
    "stalled": lambda _room: "the AI has stopped analysing — falls are not detected",
}
_RESTORED = {
    "offline": lambda room: f"the {room} camera picture is back",
    "blank": lambda room: f"the {room} camera picture is back",
    "stalled": lambda _room: "the AI is analysing again",
}
