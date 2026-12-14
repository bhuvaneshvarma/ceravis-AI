from __future__ import annotations

"""
SYSTEM problems — the device can no longer see, said out loud (review AI-07,
AI-49; plan 1E; owner 2026-11-29: "make it for now, ready to remove").

A camera that stops delivering, a picture nobody can judge (a covered lens, a
grey decoder frame, black), or an AI that stops analysing while the cameras
deliver all used to be silent: no event, and a status that still read "on".
This rule turns each into ONE `system_alert` once it has lasted
settings.system_blind_secs, and ONE `system_restored` when it is over:

  camera offline   no picture from the camera
  picture lost     pictures arrive, but none can be judged (covered, grey, black)
  AI stalled       the AI is switched on but has analysed nothing

They stay on the device (owner, 2026-12-14): never an alert, a snapshot or
any message to the app server or the carer. Each is written to the service log
and to <data>/logs/system.jsonl (GET /api/v1/logs/system, the bench monitor's
System card). To take the whole check out, remove this rule from the
RuleEngine and its settings (system_alerts_enabled, system_blind_secs).
"""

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

_FRAME_FRESH_SECS = 10.0      # a camera's last picture older than this: no picture
_ANALYSIS_FRESH_SECS = 30.0   # the detector's last result older than this: stalled
_MEASURE_EVERY_SECS = 5.0     # how often a camera's picture is judged (160 px, cheap)
AI = "__ai__"                 # the problem key of the AI itself (not a camera)
LOG_NAME = "system.jsonl"     # <data>/logs/ — what this rule saw, on the device only

logger = logging.getLogger("system")


class SystemRule:
    """One event when the device stops seeing, one when it sees again."""

    def __init__(self, camera_config: CameraConfig | None = None) -> None:
        self._cams = camera_config or CameraConfig()
        self._since: dict[tuple[str, str], float] = {}   # (camera, kind) -> onset (monotonic)
        self._raised: set[tuple[str, str]] = set()
        self._judged: dict[str, tuple[float, bool]] = {}  # camera -> (measured at, judgeable)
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
        """The device's own record of a problem: the service log and logs/system.jsonl."""
        raised = ev.event_type == "system_alert"
        (logger.warning if raised else logger.info)(
            "SYSTEM %s: %s", "problem" if raised else "back to normal", ev.detail)
        if self._book is None:
            self._book = Logbook(log_dir(settings.data_path) / LOG_NAME,
                                 max_bytes=1024 * 1024, backups=3)
        self._book.write({"ts": ev.timestamp, "state": "problem" if raised else "restored",
                          "camera": ev.camera_id or None, "text": ev.detail,
                          "held_secs": round(ev.duration_secs, 1) if ev.duration_secs else None})

    # ---- what is wrong right now -----------------------------------------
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
            # Switched off (or nobody signed in): an AI stall can neither start
            # nor end while it is off — it is not "analysing again".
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


# What the carer reads (alerts/alert_format.py puts the title in front).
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
