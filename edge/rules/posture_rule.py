from __future__ import annotations

import time
import uuid
from datetime import datetime

from common import clock
from config.settings import settings
from pose.posture_classifier import Posture
from schemas.event import Event
from rules.rule_context import RuleContext


class PostureChanges:
    TICK_SECS = 1.0

    def __init__(self) -> None:
        self._state: dict = {}
        self._pending: dict = {}

    def confirm(self, key, posture: Posture, mono: float) -> Posture | None:
        if posture == Posture.UNKNOWN:
            return None
        prev = self._state.get(key)
        if prev is None:
            self._state[key] = posture
            return None
        if posture == prev:
            self._pending.pop(key, None)
            return None
        cand = self._pending.get(key)
        if cand is None or cand[0] != posture:
            self._pending[key] = (posture, mono)
            return None
        if mono - cand[1] + self.TICK_SECS < settings.posture_event_dwell_secs:
            return None
        self._pending.pop(key, None)
        self._state[key] = posture
        return prev

    def keep(self, keys) -> None:
        for store in (self._state, self._pending):
            for key in [k for k in store if k not in keys]:
                store.pop(key, None)

    def clear(self) -> None:
        self._state.clear()
        self._pending.clear()


class PostureRule:
    def __init__(self) -> None:
        self._changes = PostureChanges()
        self._alone_at = float("-inf")
        self._spot: tuple | None = None
        self._crowded = False

    def evaluate(self, ctx: RuleContext) -> list[Event]:
        events: list[Event] = []
        now = clock.now()
        mono = time.monotonic()

        people = ctx.people(now)
        if len(people) != 1:
            self._crowded = self._crowded or len(people) > 1
            if mono - self._alone_at > settings.posture_event_gap_secs:
                self._changes.clear()
            return []
        s = people[0]
        if ((self._crowded or mono - self._alone_at > self._GAP_SECS)
                and not self._same_spot(s)):
            self._changes.clear()
        self._crowded = False
        self._alone_at = mono
        self._spot = self._where(s)
        camera_id, track_id = s.camera_id, s.track.track_id
        if s.posture != Posture.UNKNOWN:
            self._changes.keep({camera_id})
        prev = self._changes.confirm(camera_id, s.posture, mono)
        if prev is not None:
            self._on_transition(events, camera_id, track_id, prev, s.posture, now)
        return events

    _GAP_SECS = 2.0

    @staticmethod
    def _where(s) -> tuple:
        b = s.track.bbox
        return (s.camera_id, (b.x1 + b.x2) / 2.0, b.y2, max(1.0, b.y2 - b.y1))

    def _same_spot(self, s) -> bool:
        if self._spot is None:
            return False
        cam, x, y, h = self._where(s)
        pcam, px, py, ph = self._spot
        return cam == pcam and ((x - px) ** 2 + (y - py) ** 2) ** 0.5 <= 0.5 * max(h, ph)

    def _on_transition(
        self,
        events: list[Event],
        camera_id: str,
        track_id: int,
        old: Posture,
        new: Posture,
        now: datetime,
    ) -> None:
        upright = (Posture.STANDING, Posture.WALKING)
        if old == Posture.SITTING and new in upright:
            events.append(self._make("standing_up", camera_id, now, track_id))
        elif old in upright and new == Posture.SITTING:
            events.append(self._make("sitting_down", camera_id, now, track_id))
        elif new == Posture.WALKING and old != Posture.WALKING:
            events.append(self._make("walking_started", camera_id, now, track_id))
        elif old == Posture.WALKING and new == Posture.STANDING:
            events.append(self._make("walking_stopped", camera_id, now, track_id))

    @staticmethod
    def _make(event_type: str, camera_id: str, now: datetime,
              track_id: int | None = None) -> Event:
        return Event(
            event_id=str(uuid.uuid4()),
            event_type=event_type,
            camera_id=camera_id,
            room_name="",
            timestamp=now.isoformat(),
            track_id=track_id,
        )
