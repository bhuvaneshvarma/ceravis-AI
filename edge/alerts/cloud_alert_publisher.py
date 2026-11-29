from __future__ import annotations

"""
Forwards actionable alerts to the CERAVIS app server.

Subscribes to the same EventBus the MQTT publisher uses. For every enriched
event whose severity is in CLOUD_ALERT_SEVERITIES (default critical + warning),
it queues saveAlert with:
    the patient = the one the app server has this device assigned to
    alertType     = the event type, upper-cased (e.g. "FALL")
    messageText   = the event's one wording (alerts.alert_format.describe)

It does not talk to the network itself. Every upload is handed to the sender
(integration/outbox_sender.py), which sends it live at once and keeps it on the
SSD only if the send fails — so an alert raised while the internet is down is
sent when it returns, instead of being logged and lost. Detection, streaming,
recording and LAN live view are unaffected either way; only the cloud hop waits.

Handing over never blocks this loop and never raises. Stays silent if the app
server isn't configured or no account has been verified yet.
"""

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
from recording.incident_clip import build_incident_clip
from common import clock
from storage.outbox_store import (PRIORITY_ALERT, PRIORITY_AMBIENT,
                                  PRIORITY_FALL)


logger = logging.getLogger("alerts")

# event_type -> the backend AlertType enum. Explicit so the wire value is a
# deliberate contract, not an artifact of upper-casing the internal event name
# (fall -> FALL, no_motion -> NO_MOTION). Anything unmapped falls back to upper().
_ALERT_TYPE = {"fall": "FALL", "no_motion": "NO_MOTION"}

# The recipient gate exists to stop unidentified detections masquerading as the
# care recipient — but a visitor snapshot has no recipient_id BY DEFINITION, so
# without this exemption the gate silently drops every one of them with
# 'not identified as the recipient'. Imported, never re-listed: two copies of
# the same set drift the moment one is edited. An event from an infrared camera
# (Event.anyone) passes too: nobody is recognised there, so a fall or a
# no-motion is anyone's and must reach the carer (owner, 2026-11-29).
from events.event_enricher import NON_RECIPIENT_TYPES as _NON_RECIPIENT_TYPES


def held_by_recipient_gate(event) -> bool:
    """True when the recipient gate keeps this event on the device: it names
    no recipient, was not seen where nobody is recognised (Event.anyone), and
    is not one of the snapshots about someone else by definition."""
    return (not event.recipient_id and not event.anyone
            and (event.event_type or "").lower() not in _NON_RECIPIENT_TYPES)


def _priority_of(etype: str, is_alert: bool) -> int:
    """How urgently this event's uploads leave the device.

    A fall is the reason the product exists, so it and the media that proves it
    outrank everything else in the queue: raised during a backlog it is sent
    FIRST, not after the posture snapshots that happen to be older. Other alerts
    (no-motion) come next, ambient snapshots last."""
    if etype == "fall":
        return PRIORITY_FALL
    return PRIORITY_ALERT if is_alert else PRIORITY_AMBIENT


def _category_of(event) -> str:
    """The saveSnapshot `category` for an event — its alert/event type
    (FALL, NO_MOTION, …), the same vocabulary saveAlert's alertType uses."""
    et = (event.event_type or "").lower()
    return _ALERT_TYPE.get(et, et.upper())


class CloudAlertPublisher:
    def __init__(self, bus: EventBus, sender: OutboxSender) -> None:
        self._queue = bus.subscribe()
        # The ONLY way out of this process to the app server for event uploads.
        self._sender = sender
        self._account = AccountConfig()
        self._cameras = CameraConfig()
        self._severities = {s.strip().lower()
                            for s in settings.cloud_alert_severities.split(",")
                            if s.strip()}
        self._event_types = {s.strip().lower()           # alert + snapshot
                             for s in settings.cloud_alert_event_types.split(",")
                             if s.strip()}
        self._snapshot_types = {s.strip().lower()         # snapshot ONLY (no alert)
                                for s in settings.cloud_snapshot_event_types.split(",")
                                if s.strip()}
        self._recipient_only = bool(settings.cloud_alert_recipient_only)
        self._running = False
        self._thread: threading.Thread | None = None
        self._warned_no_account = False
        # recipient_id -> the outbox JOB id of that recipient's current
        # no_motion alert, so the follow-up no_motion_snapshot burst (fired
        # minute-by-minute over the rest of the slot) links back to the alert
        # that opened it. A job id, not an alertId, because offline the server
        # has not issued one yet — the sender substitutes the real alertId when
        # the alert lands, so the linkage survives an outage of any length.
        self._slot_alert_job: dict = {}
        # camera_id -> monotonic time of its last fall clip, so a burst of fall
        # events for one incident yields a single clip (fall_clip_cooldown_secs).
        self._fall_clip_at: dict = {}

    def start(self) -> None:
        if not is_configured():
            logger.info("Cloud alerts disabled (CERAVIS_API_BASE_URL not set)")
            return
        self._running = True
        self._thread = threading.Thread(
            target=self._run, daemon=True, name="cloud-alert-publisher")
        self._thread.start()
        logger.info("Cloud on — alert+snap=%s snap-only=%s recipient_only=%s",
                    sorted(self._event_types), sorted(self._snapshot_types),
                    self._recipient_only)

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
            etype = (event.event_type or "").lower()
            is_alert = etype in self._event_types          # saveAlert + saveSnapshot
            is_snap = etype in self._snapshot_types         # saveSnapshot only
            if not (is_alert or is_snap):
                continue
            if self._recipient_only and held_by_recipient_gate(event):
                # Visible on the sync console: the detection happened but the
                # track wasn't identified as the recipient, so nothing is sent.
                call_log.record(
                    "event", False, label=describe(event),
                    error="not sent — track not identified as the recipient "
                          "(no ReID lock at event time)")
                continue
            if not (self._account.get().get("email") or "").strip():
                if not self._warned_no_account:
                    logger.warning("cloud send skipped — no verified account yet "
                                   "(run setup account verification)")
                    self._warned_no_account = True
                call_log.record(
                    "event", False, label=describe(event),
                    error="not sent — no verified account (run setup step 1)")
                continue
            message = describe(event)
            # The alert is raised FIRST and its media against it, so the server
            # always sees the alert before the media that belongs to it (the
            # photo carries the alertId the alert is given) — offline or on.
            alert_job = None
            priority = _priority_of(etype, is_alert)
            if is_alert:
                alert_job = self._sender.queue_alert(
                    _ALERT_TYPE.get(etype, etype.upper()), message,
                    priority=priority)
                if etype == "no_motion" and event.recipient_id:
                    self._slot_alert_job[event.recipient_id] = alert_job
            elif etype == "no_motion_snapshot" and event.recipient_id:
                # a follow-up snap in the no_motion slot -> the slot's alert job
                alert_job = self._slot_alert_job.get(event.recipient_id)
            # Snapshot goes with both alert and snapshot-only events (Phase B will
            # populate snapshot_paths with the first/middle/last 3-frame nest).
            # The media inherits the event's urgency, so a fall's still leaves
            # with the fall rather than behind the ambient backlog.
            self._queue_snapshots(event, alert_job, priority)
            # A FALL also gets the moving footage: merge the recorded segments
            # around the instant and send that clip through the SAME saveSnapshot,
            # linked by the same alertId + annotation. Deferred (the post-roll
            # must finish writing) and best-effort — it never blocks this event.
            if is_alert and etype == "fall":
                self._schedule_fall_clip(event, message, alert_job)

    def _queue_snapshots(self, event, alert_job=None,
                         priority: int = PRIORITY_AMBIENT) -> None:
        """Queue each still tied to this alert as the multipart `image` file,
        linked to the alert's outbox job so the server-issued alertId is stamped
        on it at delivery. One today; the first/middle/last nest once Phase B
        fills snapshot_paths."""
        paths = list(event.snapshot_paths or [])
        if not paths and event.snapshot_path:
            paths = [event.snapshot_path]
        if not paths:
            return
        camera_number = room_to_enum(event.room_name)
        category = _category_of(event)
        n = len(paths)
        for i, rel in enumerate(paths):
            # Shared resolver (common.event_snapshots) — the file the enricher
            # wrote. Queued BY REFERENCE: the outbox reads it once, at send time,
            # so a still is never copied into RAM or a spool to wait its turn.
            f = snapshot_file(rel)
            if f is None:
                continue
            label = describe(event, f"frame {i + 1} of {n}" if n > 1 else None)
            self._sender.queue_snapshot(label, camera_number, image_path=f,
                                        depends_on=alert_job, category=category,
                                        priority=priority)

    # ---- fall incident clip ------------------------------------------
    def _schedule_fall_clip(self, event, text: str, alert_job) -> None:
        """Kick off the deferred fall-clip build for this event (once per camera
        per incident). Returns immediately — the merge + upload run on a daemon
        thread so the event loop is never blocked."""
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
            return                                  # same incident — one clip only
        self._fall_clip_at[event.camera_id] = now
        try:
            at = datetime.fromisoformat(event.timestamp)
            if at.tzinfo is None:
                at = at.astimezone()                # naive -> device-local
        except Exception:
            at = clock.now()
        threading.Thread(
            target=self._build_and_queue_fall_clip,
            args=(record_path_name(cam), at, text,
                  room_to_enum(event.room_name), alert_job),
            daemon=True, name="fall-clip").start()

    def _build_and_queue_fall_clip(self, rec_path, at, text, camera_number,
                                   alert_job) -> None:
        """Wait for the post-roll footage to flush, merge the clip, and queue it
        as a saveSnapshot linked to the same alert as the still.

        The clip is built from LOCAL recordings, so it is produced normally
        during an outage — the footage never depended on the internet. Only its
        upload waits in the queue."""
        # The segment covering at+post is still being written when the alert
        # fires; wait it out (post window + one segment + a small margin).
        time.sleep(settings.fall_clip_post_secs + settings.record_segment_secs + 2.0)
        try:
            clip = build_incident_clip(rec_path, at, settings.fall_clip_pre_secs,
                                       settings.fall_clip_post_secs)
        except Exception:
            logger.exception("fall clip build error (%s)", rec_path)
            clip = None
        if not clip:
            call_log.record(
                "saveSnapshot", False, label=text,
                error="fall clip not sent — no footage (recording off or nobody "
                      "in frame at the incident)")
            return
        self._sender.queue_snapshot(text, camera_number, video=clip,
                                    depends_on=alert_job, category="FALL",
                                    priority=PRIORITY_FALL)
        logger.info("fall clip queued: %d bytes, alert job=%s", len(clip),
                    alert_job)
