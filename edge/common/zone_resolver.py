from __future__ import annotations

import logging
import time

import cv2
import numpy as np

from common import zone_roles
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
            role = zone_roles.role(z.get("zone_name"))
            if role == zone_roles.IGNORED or not self._contains(z, x, y):
                continue
            if role != zone_roles.FLOOR:
                return z.get("zone_name")
            floor = floor or z.get("zone_name")
        return floor

    def is_rest(self, camera_id: str, x: float, y: float) -> bool:
        """(x, y) is inside a rest place (a bed, a sofa — zone_roles.REST),
        whatever other zone it is also in."""
        return any(zone_roles.role(z.get("zone_name")) == zone_roles.REST
                   and self._contains(z, x, y) for z in self._zones_for(camera_id))

    def is_excluded(self, camera_id: str, x: float, y: float) -> bool:
        """True if (x, y) falls in an IGNORED zone — a drawn region the analytics
        must never treat as a person (a TV, a monitor wall, a framed photo, a
        mirror). Read from the zone's name, as whole words (zone_roles): "TV
        wall" is ignored, "Monitoring desk" is not."""
        return any(zone_roles.role(z.get("zone_name")) == zone_roles.IGNORED
                   and self._contains(z, x, y) for z in self._zones_for(camera_id))
