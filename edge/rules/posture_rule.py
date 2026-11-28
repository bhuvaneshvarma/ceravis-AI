from __future__ import annotations

"""
Posture-transition events — the rule-engine face of the posture stream the
PostureTracker already maintains — narrated only while exactly ONE person is
seen (on all cameras together). With several people, whose posture changed
cannot be told apart reliably, so nothing is narrated (owner, 2026-11-28);
falls, stillness, moves and room changes still cover everyone.

Emits one snapshot-only event per CONFIRMED posture change:
  'standing_up'     : SITTING -> STANDING
  'sitting_down'    : STANDING -> SITTING
  'walking_started' : * -> WALKING
  'walking_stopped' : WALKING -> STANDING

This rule only narrates the transitions. The other depths of the same
signals live in their single owners: long-dwell welfare (frozen skeleton /
unchanged posture) is StillnessRule's job, location moves are
LocationRule's, and falls belong to the fall FSM via FallRule.

A change is narrated only once the new posture has HELD for
settings.posture_event_dwell_secs, so a brief flip (a pause between steps)
followed by a return is never announced at all.
"""

import time
import uuid
from datetime import datetime

from common import clock
from config.settings import settings
from pose.posture_classifier import Posture
from schemas.event import Event
from rules.rule_context import RuleContext


class PostureRule:
    def __init__(self) -> None:
        # camera_id -> the last posture ANNOUNCED for the one person there.
        # Keyed by the camera, not the tracker's id: with one person in the
        # home an id switch in the middle of sitting down (the tracker
        # re-detects someone who bends, turns or is briefly hidden) must not
        # restart the history, or the sitting_down it was in the middle of is
        # never announced.
        self._state: dict[str, Posture] = {}
        # camera_id -> (candidate posture, monotonic since)
        self._pending: dict[str, tuple[Posture, float]] = {}

    def evaluate(self, ctx: RuleContext) -> list[Event]:
        events: list[Event] = []
        now = clock.now()

        people = ctx.people(now)
        if len(people) != 1:
            # Nobody, or several people: forget the history, so the next lone
            # sighting starts fresh instead of comparing two people's postures.
            self._state.clear()
            self._pending.clear()
            return []
        s = people[0]
        if s.posture == Posture.UNKNOWN:
            return []                          # unreadable is not a change
        camera_id, track_id = s.camera_id, s.track.track_id
        key = camera_id
        prev = self._state.get(key)
        if prev is None:
            # First sight of them on this camera: remember their posture,
            # announce nothing. Only this one entry is kept.
            self._state = {key: s.posture}
            self._pending.clear()
            return []
        if s.posture == prev:
            self._pending.pop(key, None)       # a flip that came back: nothing
            return []
        cand = self._pending.get(key)
        mono = time.monotonic()
        if cand is None or cand[0] != s.posture:
            self._pending[key] = (s.posture, mono)
            return []
        if mono - cand[1] < settings.posture_event_dwell_secs:
            return []
        self._pending.pop(key, None)
        self._state[key] = s.posture
        self._on_transition(events, camera_id, track_id, prev, s.posture, now)
        return events

    # ----------------------------------------------------------------
    def _on_transition(
        self,
        events: list[Event],
        camera_id: str,
        track_id: int,
        old: Posture,
        new: Posture,
        now: datetime,
    ) -> None:
        # Each maps to a snapshot-only event; the publisher renders the arrow.
        if old == Posture.SITTING and new == Posture.STANDING:
            events.append(self._make("standing_up", camera_id, now, track_id))
        elif old == Posture.STANDING and new == Posture.SITTING:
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
