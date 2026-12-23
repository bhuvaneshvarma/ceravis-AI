from __future__ import annotations

import logging
import queue
import threading
import time
from datetime import datetime

from alerts.alert_format import describe
from common.event_snapshots import snapshot_file
from config.settings import settings
from config.account_config import AccountConfig
from config.camera_config import CameraConfig
from events.event_bus import EventBus
from integration import call_log
from integration.ceravis_api import is_configured, room_to_enum
from integration.outbox_sender import OutboxSender
from livestream.mediamtx_client import record_path_name
from recording.incident_clip import build_incident_clip, wait_for_footage
from common import clock
from storage.outbox_store import (PRIORITY_ALERT, PRIORITY_AMBIENT,
                                  PRIORITY_FALL)


logger = logging.getLogger("alerts")

_ALERT_TYPE = {"fall": "FALL", "no_motion": "NO_MOTION"}

_MAX_SLOTS = 32


def _priority_of(etype: str, is_alert: bool) -> int:
    if etype == "fall":
        return PRIORITY_FALL
    return PRIORITY_ALERT if is_alert else PRIORITY_AMBIENT


def _category_of(event) -> str:
    et = (event.event_type or "").lower()
    return _ALERT_TYPE.get(et, et.upper())


class CloudAlertPublisher:
    def __init__(self, bus: EventBus, sender: OutboxSender) -> None:
        self._queue = bus.subscribe()
        self._sender = sender
        self._account = AccountConfig()
        self._cameras = CameraConfig()
        self._severities = {s.strip().lower()
                            for s in settings.cloud_alert_severities.split(",")
                            if s.strip()}
        self._event_types = {s.strip().lower()
                             for s in settings.cloud_alert_event_types.split(",")
                             if s.strip()}
        self._snapshot_types = {s.strip().lower()
                                for s in settings.cloud_snapshot_event_types.split(",")
                                if s.strip()}
        self._running = False
        self._thread: threading.Thread | None = None
        self._warned_no_account = False
        self._slot_alert_job: dict = {}
        self._fall_clip_at: dict = {}

    def start(self) -> None:
        if not is_configured():
            logger.info("Cloud alerts disabled (CERAVIS_API_BASE_URL not set)")
            return
        self._running = True
        self._thread = threading.Thread(
            target=self._run, daemon=True, name="cloud-alert-publisher")
        self._thread.start()
        logger.info("Cloud on — alert+snap=%s snap-only=%s",
                    sorted(self._event_types), sorted(self._snapshot_types))

    def stop(self) -> None:
        self._running = False

    def join(self, timeout: float | None = None) -> None:
        if self._thread:
            self._thread.join(timeout)

    def _run(self) -> None:
        while self._running:
            try:
                event = self._queue.get(timeout=0.5)
            except queue.Empty:
                continue
            try:
                self._publish(event)
            except Exception:
                logger.exception("cloud publish failed for %s %s — skipped",
                                 getattr(event, "event_type", "?"),
                                 getattr(event, "event_id", "?"))

    def _publish(self, event) -> None:
        etype = (event.event_type or "").lower()
        is_alert = etype in self._event_types
        is_snap = etype in self._snapshot_types
        if not (is_alert or is_snap):
            return
        if not (self._account.get().get("email") or "").strip():
            if not self._warned_no_account:
                logger.warning("cloud send skipped — no verified account yet "
                               "(run setup account verification)")
                self._warned_no_account = True
            call_log.record(
                "event", False, label=describe(event),
                error="not sent — no verified account (run setup step 1)")
            return
        message = describe(event)
        alert_job = None
        priority = _priority_of(etype, is_alert)
        if is_alert:
            alert_job = self._sender.queue_alert(
                _ALERT_TYPE.get(etype, etype.upper()), message,
                priority=priority)
            if etype == "no_motion":
                self._slot_alert_job[(event.camera_id, event.track_id)] = alert_job
                while len(self._slot_alert_job) > _MAX_SLOTS:
                    self._slot_alert_job.pop(next(iter(self._slot_alert_job)))
        elif etype == "no_motion_snapshot":
            alert_job = self._slot_alert_job.get((event.camera_id, event.track_id))
        self._queue_snapshots(event, alert_job, priority)
        if is_alert and etype == "fall":
            self._schedule_fall_clip(event, message, alert_job)

    def _queue_snapshots(self, event, alert_job=None,
                         priority: int = PRIORITY_AMBIENT) -> None:
        paths = list(event.snapshot_paths or [])
        if not paths and event.snapshot_path:
            paths = [event.snapshot_path]
        if not paths:
            return
        camera_number = room_to_enum(event.room_name)
        category = _category_of(event)
        n = len(paths)
        for i, rel in enumerate(paths):
            f = snapshot_file(rel)
            if f is None:
                continue
            label = describe(event, f"frame {i + 1} of {n}" if n > 1 else None)
            self._sender.queue_snapshot(label, camera_number, image_path=f,
                                        depends_on=alert_job, category=category,
                                        priority=priority)

    def _schedule_fall_clip(self, event, text: str, alert_job) -> None:
        if not settings.fall_clip_enabled:
            return
        try:
            cam = self._cameras.get_by_id(event.camera_id)
        except Exception:
            cam = None
        if cam is None:
            return
        now = time.monotonic()
        last = self._fall_clip_at.get(event.camera_id, 0.0)
        if now - last < settings.fall_clip_cooldown_secs:
            return
        self._fall_clip_at[event.camera_id] = now
        try:
            at = datetime.fromisoformat(event.timestamp)
            if at.tzinfo is None:
                at = at.astimezone()
        except Exception:
            at = clock.now()
        threading.Thread(
            target=self._build_and_queue_fall_clip,
            args=(record_path_name(cam), at, text,
                  room_to_enum(event.room_name), alert_job),
            daemon=True, name="fall-clip").start()

    def _build_and_queue_fall_clip(self, rec_path, at, text, camera_number,
                                   alert_job) -> None:
        wait_for_footage(rec_path, at, settings.fall_clip_post_secs)
        try:
            clip = build_incident_clip(rec_path, at, settings.fall_clip_pre_secs,
                                       settings.fall_clip_post_secs)
        except Exception:
            logger.exception("fall clip build error (%s)", rec_path)
            clip = None
        if not clip:
            call_log.record(
                "saveSnapshotVideo", False, label=text,
                error="fall clip not sent — no footage (recording off or nobody "
                      "in frame at the incident)")
            return
        self._sender.queue_snapshot_video(text, camera_number, clip,
                                          depends_on=alert_job, category="FALL",
                                          priority=PRIORITY_FALL)
        logger.info("fall clip queued: %d bytes, alert job=%s", len(clip),
                    alert_job)
