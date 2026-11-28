from __future__ import annotations
"""
One location mechanism, for EVERY person seen, two depths of the same signal:
  room (coarse) — WHICH CAMERA sees them. Cameras map to rooms. Nobody is
                  recognised, so a room change is read from timing: a person
                  who settles on a camera in one room shortly after someone left
                  a camera in ANOTHER room moved from there = `room_transition`
                  ("kitchen → living room"), at most
                  settings.room_transition_max_gap_secs after they left (an
                  uncovered hallway). A track that merely restarts in the same
                  room (the tracker lost and re-found them) is matched to its
                  own departure first, so it never reads as a move.
  area (fine)   — WHERE INSIDE that camera their feet are, against the drawn
                  zones = `area_transition` ("stove → dining"). Needs zones;
                  without them only the room depth fires.
Both depths cover everyone, with several people in the home too (owner,
2026-11-28). Long-dwell welfare checks live in StillnessRule alone.
"""
import uuid
from datetime import datetime
from common import clock
from common.zone_resolver import ZoneResolver
from config.settings import settings
from config.camera_config import CameraConfig
from rules.rule_context import PersonSighting, RuleContext
from schemas.event import Event


class _Where:
    """Where one person (one track on one camera) is, and how settled."""
    __slots__ = ("ticks", "arrived", "area_cand", "area_ticks", "area")

    def __init__(self) -> None:
        self.ticks = 0
        self.arrived = False          # settled on this camera (STABLE_TICKS seen)
        self.area_cand: str | None = None
        self.area_ticks = 0
        self.area: str | None = None


class LocationRule:
    STABLE_TICKS = 2       # ticks settled before an arrival or an area move counts
    FRESH_SECS = 5.0       # sighting freshness (see common.freshness)

    def __init__(self, camera_config: CameraConfig | None = None,
                 zone_resolver: ZoneResolver | None = None) -> None:
        self._cams = camera_config or CameraConfig()
        self._zones = zone_resolver or ZoneResolver()
        self._people: dict[tuple[str, int], _Where] = {}
        # Rooms people recently LEFT: (room, when), oldest first. An arrival in
        # another room within the gap takes the latest one as its origin.
        self._left: list[tuple[str, datetime]] = []

    def evaluate(self, ctx: RuleContext) -> list[Event]:
        now = clock.now()
        events: list[Event] = []
        seen: set[tuple[str, int]] = set()

        for s in ctx.people(now, self.FRESH_SECS):
            key = (s.camera_id, s.track.track_id)
            seen.add(key)
            w = self._people.get(key)
            if w is None:
                w = self._people[key] = _Where()
            w.ticks += 1
            room = self._room_of(s.camera_id)

            # ---- room depth: a settled arrival, matched to a recent departure
            if not w.arrived and w.ticks >= self.STABLE_TICKS:
                w.arrived = True
                origin = self._origin(room)
                if origin:
                    events.append(self._evt("room_transition", s, now,
                                            f"{origin} → {room}"))

            # ---- area depth: zones inside this camera ---------------------
            foot_x = (s.track.bbox.x1 + s.track.bbox.x2) / 2.0
            foot_y = s.track.bbox.y2
            area = self._zones.area_for(s.camera_id, foot_x, foot_y)
            if area == w.area_cand:
                w.area_ticks += 1
            else:
                w.area_cand, w.area_ticks = area, 1
            if w.area_ticks >= self.STABLE_TICKS and area != w.area:
                prev, w.area = w.area, area
                if prev and area:
                    events.append(self._evt("area_transition", s, now,
                                            f"{prev} → {area}"))

        # People no longer seen: remember the room they left, for whoever
        # settles somewhere next; forget departures older than the gap.
        for key in [k for k in self._people if k not in seen]:
            w = self._people.pop(key)
            if w.arrived:
                self._left.append((self._room_of(key[0]), now))
        gap = settings.room_transition_max_gap_secs
        self._left = [(r, t) for r, t in self._left
                      if (now - t).total_seconds() <= gap]
        return events

    # ----------------------------------------------------------------
    def _origin(self, room: str) -> str | None:
        """The room this arrival came from, or None. A departure from the SAME
        room is the same person re-found by the tracker: it is consumed and
        nothing moved. Otherwise the latest departure from another room is the
        origin (consumed, so one departure explains one arrival)."""
        same = self._norm(room)
        for i in range(len(self._left) - 1, -1, -1):
            if self._norm(self._left[i][0]) == same:
                del self._left[i]
                return None
        for i in range(len(self._left) - 1, -1, -1):
            r = self._left[i][0]
            if r and room:
                del self._left[i]
                return r
        return None

    @staticmethod
    def _norm(room: str) -> str:
        return (room or "").strip().lower()

    def _room_of(self, camera_id: str) -> str:
        try:
            cam = self._cams.get_by_id(camera_id)
        except Exception:
            cam = None
        return (cam.room_name or "") if cam is not None else ""

    @staticmethod
    def _evt(event_type: str, s: PersonSighting, now: datetime, detail: str) -> Event:
        return Event(
            event_id=str(uuid.uuid4()),
            event_type=event_type,
            camera_id=s.camera_id,
            room_name="",            # filled by EventEnricher (camera config)
            timestamp=now.isoformat(),
            track_id=s.track.track_id,   # lets the enricher snapshot the frame
            detail=detail,
        )
