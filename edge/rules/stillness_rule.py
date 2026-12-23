from __future__ import annotations

import uuid
from datetime import datetime

from common import clock
from config.settings import settings
from ingestion import illumination
from pose.posture_classifier import Posture
from rules.person_motion import PersonMotionDetector
from schemas.event import Event
from rules.rule_context import RuleContext


_HELD = (Posture.SITTING, Posture.STANDING)


class _Burst:
    def __init__(self) -> None:
        self.n = 0
        self.last: datetime | None = None

    def reset(self) -> None:
        self.n = 0
        self.last = None

    def done(self) -> bool:
        return self.n >= settings.stillness_burst_count

    def due(self, now: datetime) -> bool:
        if self.done():
            return False
        if self.last is not None and \
                (now - self.last).total_seconds() < settings.stillness_burst_interval_secs:
            return False
        self.n += 1
        self.last = now
        return True


class _Person:
    def __init__(self) -> None:
        self.motion = PersonMotionDetector()
        self.still: float = 0.0
        self.posture: Posture | None = None
        self.posture_since: datetime | None = None
        self.nm = _Burst()
        self.nt = _Burst()
        self.verdict = None

    def track_posture(self, posture: Posture, now: datetime) -> None:
        if posture != self.posture:
            self.posture = posture
            self.posture_since = now
            self.nt.reset()

    def posture_held(self, now: datetime) -> float:
        return (now - self.posture_since).total_seconds() if self.posture_since else 0.0

    def restart_motion_and_posture(self, now: datetime) -> None:
        self.motion.reset()
        self.still = 0.0
        self.posture_since = now

    def restart_posture(self, now: datetime) -> None:
        self.posture_since = now


class StillnessRule:
    FRESH_SECS = 5.0

    def __init__(self) -> None:
        self._people: dict[tuple[str, int], _Person] = {}

    def evaluate(self, ctx: RuleContext) -> list[Event]:
        now = clock.now()
        people = ctx.people(now, self.FRESH_SECS)
        alone = len(people) == 1
        events: list[Event] = []
        seen: set[tuple[str, int]] = set()
        window = settings.stillness_window_secs

        for s in people:
            cam, tid = s.camera_id, s.track.track_id
            key = (cam, tid)
            seen.add(key)
            p = self._people.get(key)
            if p is None:
                p = self._people[key] = _Person()

            frame = None
            if ctx.frames is not None:
                fd = ctx.frames.get(cam)
                frame = fd.frame if fd is not None else None
            p.verdict = p.motion.update(cam, s.keypoints, s.track.bbox, frame, now,
                                        scene_epoch=illumination.epoch(cam))
            if p.verdict.moving:
                p.nm.reset()
            p.still = p.verdict.still_secs
            p.track_posture(s.posture, now)

            if p.still >= window:
                events += self._burst(p.nm, now, cam, tid, p.restart_motion_and_posture,
                                      held=p.still)
            elif alone and p.posture_held(now) >= window and s.posture in _HELD:
                events += self._burst(p.nt, now, cam, tid, p.restart_posture,
                                      held=p.posture_held(now), posture=s.posture)

        for key in [k for k in self._people if k not in seen]:
            del self._people[key]
        return events

    def status(self, now: datetime | None = None) -> list[dict]:
        now = now or clock.now()
        out = [{"camera_id": cam, "track_id": tid, "still_secs": p.still,
                "posture": p.posture.value if p.posture else None,
                "posture_held_secs": p.posture_held(now), "verdict": p.verdict}
               for (cam, tid), p in self._people.items()]
        return sorted(out, key=lambda r: r["still_secs"], reverse=True)

    @staticmethod
    def _burst(burst: _Burst, now, cam, tid, on_done, *, held: float,
               posture: Posture | None = None) -> list[Event]:
        events: list[Event] = []
        if burst.due(now):
            if posture is None:
                etype = "no_motion" if burst.n == 1 else "no_motion_snapshot"
            else:
                etype = "no_transition_snapshot"
            events.append(Event(
                event_id=str(uuid.uuid4()), event_type=etype, camera_id=cam,
                room_name="", timestamp=now.isoformat(),
                track_id=tid, duration_secs=held,
                detail=posture.value if posture is not None else None))
        if burst.done():
            on_done(now)
            burst.reset()
        return events
