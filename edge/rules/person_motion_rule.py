from __future__ import annotations

import time
import uuid
from collections import Counter

from common import clock
from config.settings import settings
from pose.posture_classifier import Posture
from rules.posture_rule import PostureChanges
from rules.rule_context import RuleContext
from schemas.event import Event


class PersonMotionRule:
    def __init__(self) -> None:
        self._changes = PostureChanges()
        self._seen: dict[tuple, float] = {}
        self._burst: dict[tuple, float] = {}
        self._burst_at: float | None = None
        self._last_sent = float("-inf")

    def evaluate(self, ctx: RuleContext) -> list[Event]:
        if not settings.person_motion_snapshots_enabled:
            return []
        now = clock.now()
        mono = time.monotonic()
        people = ctx.people(now)

        changed: list[tuple] = []
        for s in people:
            key = (s.camera_id, s.track.track_id)
            self._seen[key] = mono
            if self._changes.confirm(key, s.posture, mono) is None:
                continue
            if s.posture == Posture.FALLEN and ctx.posture_tracker.fall_alerted(*key):
                continue
            changed.append(key)
        self._forget(mono)

        if len(self._seen) < 2:
            self._burst.clear()
            self._burst_at = None
            return []
        if mono - self._last_sent < settings.person_motion_interval_secs:
            return []
        for key in changed:
            self._burst[key] = mono
        if self._burst and self._burst_at is None:
            self._burst_at = mono
        if self._burst_at is None or mono - self._burst_at < settings.person_motion_gather_secs:
            return []

        movers = list(self._burst)
        self._burst.clear()
        self._burst_at = None
        if not movers:
            return []
        self._last_sent = mono
        return [self._event(movers, self._seen, now)]

    @staticmethod
    def _event(movers: list[tuple], in_view_keys, now) -> Event:
        per_cam: dict[str, list[int]] = {}
        for camera_id, track_id in movers:
            per_cam.setdefault(camera_id, []).append(track_id)
        in_view = Counter(camera_id for camera_id, _ in in_view_keys)
        camera_id = max(per_cam, key=lambda c: (len(per_cam[c]), in_view[c]))
        here = per_cam.pop(camera_id)
        return Event(
            event_id=str(uuid.uuid4()),
            event_type="person_motion_snapshot",
            camera_id=camera_id,
            room_name="",
            timestamp=now.isoformat(),
            track_id=here[-1],
            people=len(here),
            moving_elsewhere={c: len(t) for c, t in per_cam.items()} or None,
        )

    def _forget(self, mono: float) -> None:
        gone = [k for k, t in self._seen.items() if mono - t > settings.tracker_lost_secs]
        for key in gone:
            self._seen.pop(key, None)
            self._burst.pop(key, None)
        if gone:
            self._changes.keep(self._seen)
