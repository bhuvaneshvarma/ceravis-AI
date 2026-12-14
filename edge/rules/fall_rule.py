from __future__ import annotations

"""
Fall events — the rule-engine face of the ONE fall machine in
posture_classifier. The machine owns the whole signal: its DOWN state is the
FALLEN posture label AND, at/near the ground, the alert — raised the instant a
fall is detected (falls are prioritised; there is no post-fall wait). This rule
just drains confirmations:
  1. confirm_fall() returns True once per fall (one-shot) and enforces the
     per-track cooldown window.
  2. A confirmation fires even if the person has already gotten back up by
     this 1 Hz tick — a fall the person recovered from is still a fall.
  3. A person lost from view while down (PostureTracker.check_vanished) is
     marked at the start of each tick and drained the same way.
  4. ONE fall, ONE alert. The machine's second alert of an episode (first
     read at furniture height, then at floor height) is sent only when the
     first went out as "lying down" — a roll out of bed. When the first was
     already a fall, the second is the same fall landing lower and is not sent
     (2026-12-09 and 12-14: one fall alerted twice, 1 s apart, with no rest
     zone drawn).

Scans EVERY tracked person on every camera: a fall by anyone is an alert.
"""

import logging
import uuid
from common import clock
from common.freshness import POSTURE_FRESH_SECS, is_fresh
from common.zone_resolver import ZoneResolver
from schemas.event import Event
from rules.rule_context import RuleContext


logger = logging.getLogger("rules.fall")


class FallRule:
    FRESH_SECS = POSTURE_FRESH_SECS   # ignore stale posture records (idle cameras)

    def __init__(self, zone_resolver: ZoneResolver | None = None) -> None:
        self._zones = zone_resolver or ZoneResolver()
        self._at_rest: dict = {}      # (camera, track) -> its last alert was "lying down"

    def evaluate(self, ctx: RuleContext) -> list[Event]:
        events: list[Event] = []
        now = clock.now()
        tracker = ctx.posture_tracker
        # A person the detector lost from view while down is marked first, so
        # the loop below drains it like any other fall.
        tracker.check_vanished(now)

        current = set()
        for camera_id, per_track in ctx.postures.get_all().items():
            for track_id, rec in per_track.items():
                current.add((camera_id, track_id))
                if not is_fresh(rec.timestamp, now, self.FRESH_SECS):
                    continue
                if not tracker.confirm_fall(camera_id, track_id):
                    continue
                key = (camera_id, track_id)
                if tracker.fall_deeper(camera_id, track_id) and not self._at_rest.get(key):
                    logger.info("fall camera=%s track=%s landed lower: the same fall, "
                                "alerted already", camera_id, track_id)
                    continue
                self._at_rest[key] = self._lies_at_rest(
                    ctx, camera_id, track_id, tracker.fall_drop(camera_id, track_id))
                events.append(
                    Event(
                        event_id=str(uuid.uuid4()),
                        event_type="fall",
                        camera_id=camera_id,
                        room_name="",   # filled by EventEnricher (camera config)
                        timestamp=now.isoformat(),
                        track_id=track_id,   # lets the enricher resolve area + box
                        below_standing=tracker.fall_drop(camera_id, track_id),
                    )
                )
                logger.warning(
                    "FALL camera=%s track=%s torso=%.0fdeg way=%s",
                    camera_id, track_id, rec.torso_angle_deg,
                    tracker.fall_way(camera_id, track_id) or "?",
                )
        for key in [k for k in self._at_rest if k not in current]:
            self._at_rest.pop(key, None)      # bounded to the people on record
        return events

    def _lies_at_rest(self, ctx: RuleContext, camera_id: str, track_id: int,
                      below: float | None) -> bool:
        """This alert goes out as "lying down" — the enricher's decision, read
        from the same box and the same zones (ZoneResolver.lies_at_rest)."""
        result = ctx.tracks.get(camera_id)
        for t in (result.tracks if result is not None else []):
            if t.track_id == track_id:
                b = t.bbox
                return self._zones.lies_at_rest(
                    camera_id, (b.x1 + b.x2) / 2.0, b.y2, below)
        return False
