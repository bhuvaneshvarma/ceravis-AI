from __future__ import annotations
import uuid
from datetime import datetime
from common import clock
from common.zone_resolver import ZoneResolver
from config.settings import settings
from config.camera_config import CameraConfig
from rules.rule_context import PersonSighting, RuleContext
from schemas.event import Event


class _Where:
    __slots__ = ("ticks", "arrived", "last", "area_cand", "area_ticks", "area")

    def __init__(self, now: datetime) -> None:
        self.ticks = 0
        self.arrived = False
        self.last = now
        self.area_cand: str | None = None
        self.area_ticks = 0
        self.area: str | None = None


class LocationRule:
    STABLE_TICKS = 2
    FRESH_SECS = 5.0

    def __init__(self, camera_config: CameraConfig | None = None,
                 zone_resolver: ZoneResolver | None = None) -> None:
        self._cams = camera_config or CameraConfig()
        self._zones = zone_resolver or ZoneResolver()
        self._people: dict[tuple[str, int], _Where] = {}
        self._left: list[tuple[str, datetime]] = []

    def evaluate(self, ctx: RuleContext) -> list[Event]:
        now = clock.now()
        events: list[Event] = []
        sightings = ctx.people(now, self.FRESH_SECS)
        self._depart({(s.camera_id, s.track.track_id) for s in sightings},
                     set(ctx.fresh_tracks(now, self.FRESH_SECS)), now)

        for s in sightings:
            key = (s.camera_id, s.track.track_id)
            w = self._people.get(key)
            if w is None:
                w = self._people[key] = _Where(now)
            w.ticks += 1
            w.last = now
            room = self._room_of(s.camera_id)

            if not w.arrived and w.ticks >= self.STABLE_TICKS:
                w.arrived = True
                origin = self._origin(room)
                if origin:
                    events.append(self._evt("room_transition", s, now,
                                            f"{origin} → {room}"))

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
        return events

    def _depart(self, seen: set[tuple[str, int]], live: set[str],
                now: datetime) -> None:
        gap = settings.room_transition_max_gap_secs
        for key in [k for k in self._people if k not in seen]:
            w = self._people[key]
            if key[0] not in live:
                if (now - w.last).total_seconds() > gap:
                    del self._people[key]
                continue
            del self._people[key]
            if w.arrived:
                self._left.append((self._room_of(key[0]), w.last))
        self._left = [(r, t) for r, t in self._left
                      if (now - t).total_seconds() <= gap]

    def _origin(self, room: str) -> str | None:
        same = self._norm(room)
        for i in range(len(self._left) - 1, -1, -1):
            if self._norm(self._left[i][0]) == same:
                del self._left[i]
                return None
        if not same:
            return None
        others = [d for d in self._left if d[0]]
        rooms = {self._norm(r) for r, _ in others}
        if len(rooms) != 1:
            self._left = [d for d in self._left if self._norm(d[0]) not in rooms]
            return None
        latest = max(others, key=lambda d: d[1])
        self._left.remove(latest)
        return latest[0]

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
            room_name="",
            timestamp=now.isoformat(),
            track_id=s.track.track_id,
            detail=detail,
        )
