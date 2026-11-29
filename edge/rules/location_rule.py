from __future__ import annotations
"""
One location mechanism, for EVERY person seen, two depths of the same signal:
  room (coarse) — WHICH CAMERA sees them. Cameras map to rooms. Nobody is
                  recognised and a track id never crosses cameras (each camera
                  has its own tracker), so a room change is read from timing:
                  a person who settles on a camera in one room after someone
                  left a camera in ANOTHER room, at most
                  settings.room_transition_max_gap_secs before (an uncovered
                  hallway), moved from there = `room_transition`
                  ("kitchen → living room"). It is claimed only when the
                  origin is not in doubt (see _origin):
                    - a departure from the SAME room is the tracker re-finding
                      someone there (lost behind a carer, a new id): no move;
                    - departures from SEVERAL other rooms: who came from where
                      cannot be told: no move, and those departures are dropped;
                    - an arrival never waits for a departure after it: with
                      several people, the one leaving later may be someone
                      else. Seen on both cameras for one tick (a doorway, or
                      one camera a frame behind the other) still pairs —
                      departures are taken first in a tick; for two ticks or
                      more it does not, so two cameras must not see the same
                      spot (mask it on one camera with an ignored zone).
                  A camera that stops delivering (offline, stream dropped)
                  says nothing about where its people went: they are held
                  until it delivers again, never counted as leaving.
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
    __slots__ = ("ticks", "arrived", "last", "area_cand", "area_ticks", "area")

    def __init__(self, now: datetime) -> None:
        self.ticks = 0
        self.arrived = False          # settled on this camera (STABLE_TICKS seen)
        self.last = now               # the last tick they were seen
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
        # Rooms people recently LEFT: (room, when last seen). An arrival in
        # another room within the gap takes one as its origin (_origin).
        self._left: list[tuple[str, datetime]] = []

    def evaluate(self, ctx: RuleContext) -> list[Event]:
        now = clock.now()
        events: list[Event] = []
        sightings = ctx.people(now, self.FRESH_SECS)
        # Departures first: someone gone from one camera and settling on
        # another in the same tick is a handover (cameras lag each other by a
        # frame or two), not an arrival from nowhere.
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
        return events

    # ----------------------------------------------------------------
    def _depart(self, seen: set[tuple[str, int]], live: set[str],
                now: datetime) -> None:
        """People no longer seen. On a camera still delivering (`live`) they
        LEFT: the room they left, when last seen, is a possible origin for
        whoever settles somewhere next. On a camera that stopped delivering
        they are held as they were — it went blind, they did not leave — until
        it delivers again (a new track for the same person is then a restart,
        as usual) or the gap has passed (forgotten). Departures older than the
        gap are forgotten."""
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
        """The room this arrival came from, or None.

        A departure from the SAME room is the same person re-found by the
        tracker: it is consumed and nothing moved. Otherwise, departures from
        ONE other room: the move is from there (the latest is consumed, so one
        departure explains one arrival). From SEVERAL other rooms the origin is
        unknown — nobody is recognised — so nothing moved, and those departures
        are dropped: whichever one is left would be paired with the wrong
        person next."""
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
            room_name="",            # filled by EventEnricher (camera config)
            timestamp=now.isoformat(),
            track_id=s.track.track_id,   # lets the enricher snapshot the frame
            detail=detail,
        )
