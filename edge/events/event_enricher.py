from __future__ import annotations

import logging
from pathlib import Path

import cv2

from alerts.alert_format import describe, place
from common import clock, event_snapshots
from common.zone_resolver import ZoneResolver
from config.settings import settings
from config.camera_config import CameraConfig
from rules.rule_context import RuleContext
from schemas.event import Event


logger = logging.getLogger("rules")

_ALERT_MAP: dict[str, tuple[str, str]] = {
    "fall": ("critical", "Fall detected"),
    "lying_down": ("warning", "Lying down"),
    "standing_up": ("info", "Stood up"),
    "sitting_down": ("info", "Sat down"),
    "walking_started": ("info", "Started walking"),
    "walking_stopped": ("info", "Stopped walking"),
    "no_motion": ("critical", "No motion"),
    "no_motion_snapshot": ("info", "No motion"),
    "no_transition_snapshot": ("info", "No transition"),
    "person_motion_snapshot": ("info", "Person moving"),
    "system_alert": ("critical", "System problem"),
    "system_restored": ("info", "System back to normal"),
    "area_transition": ("info", "Moved area"),
    "room_transition": ("info", "Changed room"),
}


class EventEnricher:
    def __init__(
        self,
        camera_config: CameraConfig | None = None,
        zone_resolver: ZoneResolver | None = None,
    ) -> None:
        self._cams = camera_config or CameraConfig()
        self._zones = zone_resolver or ZoneResolver()
        self._events_root = event_snapshots.events_root()

    def enrich(self, event: Event, ctx: RuleContext) -> Event:
        cam = self._cams.get_by_id(event.camera_id)
        if cam is not None and not event.room_name:
            event.room_name = cam.room_name

        bbox = self._track_bbox(event, ctx)
        area, rest = None, False
        if bbox is not None:
            foot_x = (bbox[0] + bbox[2]) / 2.0
            foot_y = bbox[3]
            area = self._zones.area_for(event.camera_id, foot_x, foot_y)
            rest = (event.event_type == "fall" and self._zones.lies_at_rest(
                event.camera_id, foot_x, foot_y, event.below_standing))
            event.zone_name = area

        if rest:
            event.event_type = "lying_down"

        severity, title = _ALERT_MAP.get(
            event.event_type, ("info", event.event_type.replace("_", " ")))
        event.severity = severity
        event.title = title
        event.co_present = self._co_present(event, ctx)
        self._name_other_rooms(event)
        event.message = describe(event)

        self._write_snapshot(event, ctx, bbox, area)
        return event

    def _co_present(self, event, ctx) -> str | None:
        if event.track_id is None:
            return None
        tracks = getattr(ctx, "tracks", None)
        if tracks is None:
            return None
        try:
            fresh = ctx.fresh_tracks(clock.now())
        except Exception:
            return None
        result = fresh.get(event.camera_id)
        if result is None:
            return None
        others = sum(1 for t in result.tracks if t.track_id != event.track_id
                     and ctx.is_person(event.camera_id, t))
        others = max(0, others - ((event.people or 1) - 1))
        if others == 0:
            return None
        return f"{others} other {'person' if others == 1 else 'people'} in view"

    def _name_other_rooms(self, event: Event) -> None:
        counts = event.moving_elsewhere
        if not counts:
            return
        rooms: dict[str, int] = {}
        for camera_id, n in counts.items():
            cam = self._cams.get_by_id(camera_id)
            room = (cam.room_name if cam is not None else "") or camera_id
            if room == event.room_name:
                event.people = (event.people or 1) + n
            else:
                rooms[room] = rooms.get(room, 0) + n
        event.detail = " · ".join(
            f"{n} moving in {place(room)}" for room, n in rooms.items()) or None


    def _track_bbox(self, event: Event, ctx: RuleContext):
        if event.track_id is None:
            return None
        result = ctx.tracks.get(event.camera_id)
        if result is None:
            return None
        for t in result.tracks:
            if t.track_id == event.track_id:
                return (t.bbox.x1, t.bbox.y1, t.bbox.x2, t.bbox.y2)
        return None

    def _write_snapshot(self, event: Event, ctx: RuleContext, bbox, area) -> None:
        try:
            fd = ctx.frames.get(event.camera_id)
            if fd is None:
                return
            day = clock.now().strftime("%Y-%m-%d")
            rel = Path(settings.device_id) / day / f"{event.event_id}.jpg"
            out = self._events_root / rel
            out.parent.mkdir(parents=True, exist_ok=True)
            frame = fd.frame
            h, w = frame.shape[:2]
            cap = int(settings.event_snapshot_max_px)
            if cap > 0 and max(h, w) > cap:
                s = cap / float(max(h, w))
                frame = cv2.resize(frame, (int(w * s), int(h * s)),
                                   interpolation=cv2.INTER_AREA)
            cv2.imwrite(str(out), frame,
                        [cv2.IMWRITE_JPEG_QUALITY, int(settings.event_snapshot_quality)])
            event.snapshot_path = str(rel).replace("\\", "/")
        except Exception:
            logger.exception("snapshot write failed event=%s", event.event_id)

    def snapshot_file(self, snapshot_path: str) -> Path | None:
        return event_snapshots.snapshot_file(snapshot_path)
