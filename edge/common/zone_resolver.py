from __future__ import annotations

import logging
import time

import cv2
import numpy as np

from common import zone_roles
from config.settings import settings
from config.zone_config import ZoneConfig


logger = logging.getLogger("rules")


class ZoneResolver:
    """
    Resolve which named functional area (zone) a point falls in, per camera.

    Zones are the named polygons drawn during setup (fridge, bed, couch, …).
    Membership is a point-in-polygon test on the person's FOOT point (the
    bottom-centre of the bbox) — that's where the person actually stands, so it
    maps a body to a floor area far better than the bbox centre.

    Zone polygons are cached per camera for a few seconds: the rule enricher
    reads them at 1 Hz and the recording trigger at 2 Hz, and re-reading
    zones.json on every one of those was needless disk churn. A drawn zone still
    takes effect within the TTL, which is imperceptible against setup.
    """

    _CACHE_TTL_SECS = 5.0

    def __init__(self, zone_config: ZoneConfig | None = None) -> None:
        self._zones = zone_config or ZoneConfig()
        self._cache: dict[str, tuple[float, list]] = {}   # cam -> (loaded_at, zones)

    def _zones_for(self, camera_id: str) -> list:
        now = time.monotonic()
        hit = self._cache.get(camera_id)
        if hit is not None and (now - hit[0]) < self._CACHE_TTL_SECS:
            return hit[1]
        try:
            zones = self._zones.get_for_camera(camera_id)
        except Exception:
            logger.exception("zone lookup failed camera=%s", camera_id)
            zones = hit[1] if hit is not None else []      # serve stale over nothing
        self._cache[camera_id] = (now, zones)
        return zones

    @staticmethod
    def _contains(zone: dict, x: float, y: float) -> bool:
        poly = zone.get("polygon") or []
        if len(poly) < 3:
            return False
        contour = np.asarray(poly, dtype=np.int32).reshape(-1, 1, 2)
        return cv2.pointPolygonTest(contour, (float(x), float(y)), False) >= 0

    def area_for(self, camera_id: str, x: float, y: float) -> str | None:
        """The place to name for a person whose feet are at (x, y): the first
        zone containing it, in drawing order — a named area or a rest place
        before a floor, which usually spans the room around them (on the bed
        drawn over the bedroom floor is "Bed"). An ignored zone names nothing."""
        floor = None
        for z in self._zones_for(camera_id):
            role = zone_roles.of(z)
            if role == zone_roles.IGNORED or not self._contains(z, x, y):
                continue
            if not zone_roles.is_broad(z.get("zone_name")):
                return z.get("zone_name")
            floor = floor or z.get("zone_name")
        return floor

    def is_rest(self, camera_id: str, x: float, y: float) -> bool:
        """(x, y) is inside a rest place (a bed, a sofa — zone_roles.REST),
        whatever other zone it is also in."""
        return any(zone_roles.of(z) == zone_roles.REST
                   and self._contains(z, x, y) for z in self._zones_for(camera_id))

    def lies_at_rest(self, camera_id: str, x: float, y: float,
                     below_standing: float | None) -> bool:
        """A fall with the feet at (x, y) is "lying down", not a fall: inside a
        rest place AND at furniture height — hips less than
        settings.rest_lying_max_drop torso lengths below the person's own
        standing height. On the floor, or when that height is not known, it
        is a fall: a fall out of bed alerts."""
        return (below_standing is not None
                and below_standing < settings.rest_lying_max_drop
                and self.is_rest(camera_id, x, y))

    def excludes(self, camera_id: str, x1: float, y1: float,
                 x2: float, y2: float) -> bool:
        """True if this person box lies inside an IGNORED zone — at least
        settings.ignore_zone_min_inside of its area. The installer chose
        "Ignore" for a TV, a mirror, a picture (zone_roles; a zone saved before
        that choice existed is read from its name): a reflection or a figure on
        a screen is drawn whole inside it. A real person in front of it is
        nearer the camera — larger than the zone, or reaching below it with
        their feet on the floor in front of the wall — and is kept."""
        area = max(0.0, x2 - x1) * max(0.0, y2 - y1)
        if area <= 0.0:
            return False
        # (less a rounding hair: a box wholly inside must count at 100 %)
        need = settings.ignore_zone_min_inside * area * (1.0 - 1e-9)
        return any(zone_roles.of(z) == zone_roles.IGNORED
                   and _overlap(z.get("polygon") or [], x1, y1, x2, y2) >= need
                   for z in self._zones_for(camera_id))


def _overlap(poly, x1: float, y1: float, x2: float, y2: float) -> float:
    """Area of a polygon (any shape, e.g. a concave zone) inside the rectangle
    (x1, y1)-(x2, y2): the polygon clipped by each edge of the rectangle in turn
    (Sutherland-Hodgman — the clip window must be convex, the polygon need
    not be), then the shoelace area."""
    pts = [(float(p[0]), float(p[1])) for p in poly]

    def at_x(x):
        return lambda a, b: (x, a[1] + (b[1] - a[1]) * (x - a[0]) / (b[0] - a[0]))

    def at_y(y):
        return lambda a, b: (a[0] + (b[0] - a[0]) * (y - a[1]) / (b[1] - a[1]), y)

    for keep, cut in ((lambda p: p[0] >= x1, at_x(x1)), (lambda p: p[0] <= x2, at_x(x2)),
                      (lambda p: p[1] >= y1, at_y(y1)), (lambda p: p[1] <= y2, at_y(y2))):
        if len(pts) < 3:
            return 0.0
        out = []
        for i, cur in enumerate(pts):
            prev = pts[i - 1]
            if keep(cur):
                if not keep(prev):
                    out.append(cut(prev, cur))     # entering: the crossing point
                out.append(cur)
            elif keep(prev):
                out.append(cut(prev, cur))         # leaving: the crossing point
        pts = out
    if len(pts) < 3:
        return 0.0
    return abs(sum(a[0] * b[1] - b[0] * a[1]
                   for a, b in zip(pts, pts[1:] + pts[:1]))) / 2.0
