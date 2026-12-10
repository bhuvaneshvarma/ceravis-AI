from __future__ import annotations

"""
"Person moving" — with SEVERAL people in view, ONE merged snapshot when people
change posture (owner, 2026-11-30).

With one person in view, PostureRule narrates each change ("Sat down",
"Started walking"). With two or more, whose posture changed cannot be told
apart reliably, so this rule says instead how many people moved, room by room,
in ONE alert:

    "2 people moving in Lounge · 1 moving in Living Room"

Moving means a posture CHANGE between standing, sitting, walking and lying
(the FALLEN label), held for posture_event_dwell_secs — the same confirmation
PostureRule uses (PostureChanges), so a brief flip is nothing. A hand
movement, a lean or a turn of the head changes no posture and sends nothing;
a first sighting is not a change. A lying down whose fall (or lying-down)
alert already went out is not counted again: falls alert for everyone,
separately (FallRule).

One alert per burst, at most one per person_motion_interval_secs overall:
the first confirmed change opens a burst; changes on every camera in the next
person_motion_gather_secs join it; then ONE event goes out, its photo from the
busiest room (the most people moving there). Changes during the cooldown after
it are not saved up — the alert is about the moment its photo shows. The rule
engine drops it when the same camera produced another event in the same tick:
one moment, one picture.
"""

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
    """One merged snapshot of posture changes while several people are seen."""

    def __init__(self) -> None:
        # Keyed (camera_id, track_id): with several people, each is followed on
        # their own. Forgotten once unseen longer than the tracker keeps a lost
        # track — someone hidden for a moment comes back under the same id.
        self._changes = PostureChanges()
        self._seen: dict[tuple, float] = {}      # key -> monotonic, last seen
        self._burst: dict[tuple, float] = {}     # key -> monotonic of its change
        self._burst_at: float | None = None      # monotonic, the burst opened
        self._last_sent = float("-inf")          # monotonic, the overall budget

    # ---- main ---------------------------------------------------------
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
                continue                       # the fall alert reports that moment
            changed.append(key)
        self._forget(mono)

        # In view: everyone seen within the time the tracker keeps a lost track,
        # so one missed detection does not end a burst.
        if len(self._seen) < 2:
            # One person: PostureRule narrates. A burst is about several people
            # seen together, so one that has dropped to one is dropped.
            self._burst.clear()
            self._burst_at = None
            return []
        if mono - self._last_sent < settings.person_motion_interval_secs:
            return []                          # cooldown: changes are not saved up
        for key in changed:
            self._burst[key] = mono
        if self._burst and self._burst_at is None:
            self._burst_at = mono
        if self._burst_at is None or mono - self._burst_at < settings.person_motion_gather_secs:
            return []

        movers = list(self._burst)             # still in view: _forget kept them
        self._burst.clear()
        self._burst_at = None
        if not movers:
            return []
        self._last_sent = mono
        return [self._event(movers, self._seen, now)]

    # ---- the one event --------------------------------------------------
    @staticmethod
    def _event(movers: list[tuple], in_view_keys, now) -> Event:
        """The photo comes from the busiest room: the most people moving there,
        then the most people in view; the other cameras ride along as counts."""
        per_cam: dict[str, list[int]] = {}
        for camera_id, track_id in movers:     # in the order they moved
            per_cam.setdefault(camera_id, []).append(track_id)
        in_view = Counter(camera_id for camera_id, _ in in_view_keys)
        camera_id = max(per_cam, key=lambda c: (len(per_cam[c]), in_view[c]))
        here = per_cam.pop(camera_id)
        return Event(
            event_id=str(uuid.uuid4()),
            event_type="person_motion_snapshot",
            camera_id=camera_id,
            room_name="",                      # filled by EventEnricher
            timestamp=now.isoformat(),
            track_id=here[-1],                 # the latest to move here
            people=len(here),
            moving_elsewhere={c: len(t) for c, t in per_cam.items()} or None,
        )

    # ---- housekeeping --------------------------------------------------
    def _forget(self, mono: float) -> None:
        """Track ids only grow: drop everyone unseen longer than the tracker
        keeps a lost track."""
        gone = [k for k, t in self._seen.items() if mono - t > settings.tracker_lost_secs]
        for key in gone:
            self._seen.pop(key, None)
            self._burst.pop(key, None)
        if gone:
            self._changes.keep(self._seen)
