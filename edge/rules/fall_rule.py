from __future__ import annotations

import logging
import uuid
from common import clock
from common.freshness import POSTURE_FRESH_SECS, is_fresh
from common.zone_resolver import ZoneResolver
from schemas.event import Event
from rules.rule_context import RuleContext


logger = logging.getLogger("rules.fall")


class FallRule:
    FRESH_SECS = POSTURE_FRESH_SECS

    def __init__(self, zone_resolver: ZoneResolver | None = None) -> None:
        self._zones = zone_resolver or ZoneResolver()
        self._at_rest: dict = {}

    def evaluate(self, ctx: RuleContext) -> list[Event]:
        events: list[Event] = []
        now = clock.now()
        tracker = ctx.posture_tracker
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
                        room_name="",
                        timestamp=now.isoformat(),
                        track_id=track_id,
                        below_standing=tracker.fall_drop(camera_id, track_id),
                    )
                )
                logger.warning(
                    "FALL camera=%s track=%s torso=%.0fdeg way=%s",
                    camera_id, track_id, rec.torso_angle_deg,
                    tracker.fall_way(camera_id, track_id) or "?",
                )
        for key in [k for k in self._at_rest if k not in current]:
            self._at_rest.pop(key, None)
        return events

    def _lies_at_rest(self, ctx: RuleContext, camera_id: str, track_id: int,
                      below: float | None) -> bool:
        result = ctx.tracks.get(camera_id)
        for t in (result.tracks if result is not None else []):
            if t.track_id == track_id:
                b = t.bbox
                return self._zones.lies_at_rest(
                    camera_id, (b.x1 + b.x2) / 2.0, b.y2, below)
        return False
