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
    _CACHE_TTL_SECS = 5.0

    def __init__(self, zone_config: ZoneConfig | None = None) -> None:
        self._zones = zone_config or ZoneConfig()
        self._cache: dict[str, tuple[float, list]] = {}

    def _zones_for(self, camera_id: str) -> list:
        now = time.monotonic()
        hit = self._cache.get(camera_id)
        if hit is not None and (now - hit[0]) < self._CACHE_TTL_SECS:
            return hit[1]
        try:
            zones = self._zones.get_for_camera(camera_id)
        except Exception:
            logger.exception("zone lookup failed camera=%s", camera_id)
            zones = hit[1] if hit is not None else []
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
        return any(zone_roles.of(z) == zone_roles.REST
                   and self._contains(z, x, y) for z in self._zones_for(camera_id))

    def lies_at_rest(self, camera_id: str, x: float, y: float,
                     below_standing: float | None) -> bool:
        return (below_standing is not None
                and below_standing < settings.rest_lying_max_drop
                and self.is_rest(camera_id, x, y))

    def excludes(self, camera_id: str, x1: float, y1: float,
                 x2: float, y2: float) -> bool:
        area = max(0.0, x2 - x1) * max(0.0, y2 - y1)
        if area <= 0.0:
            return False
        need = settings.ignore_zone_min_inside * area * (1.0 - 1e-9)
        return any(zone_roles.of(z) == zone_roles.IGNORED
                   and _overlap(z.get("polygon") or [], x1, y1, x2, y2) >= need
                   for z in self._zones_for(camera_id))


def _overlap(poly, x1: float, y1: float, x2: float, y2: float) -> float:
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
                    out.append(cut(prev, cur))
                out.append(cur)
            elif keep(prev):
                out.append(cut(prev, cur))
        pts = out
    if len(pts) < 3:
        return 0.0
    return abs(sum(a[0] * b[1] - b[0] * a[1]
                   for a, b in zip(pts, pts[1:] + pts[:1]))) / 2.0
