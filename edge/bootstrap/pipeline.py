from __future__ import annotations

"""
Edge processing pipeline assembly — builds, starts and stops every runner, and
exposes the shared buffers/services for the API layer.

Kept out of main.py so that file stays a thin FastAPI wiring shell. Behaviour is
identical to the original inline lifespan: each stage is optional (guarded), and
the pipeline degrades gracefully when a component (an engine) is missing.
"""

import logging
import socket

from config.settings import settings

from ingestion.camera_manager import CameraManager
from detection.detection_buffer import DetectionBuffer
from detection.detection_runner import DetectionRunner
from tracking.track_buffer import TrackBuffer
from pose.pose_buffer import PoseBuffer
from pose.posture_buffer import PostureBuffer
from events.event_bus import EventBus
from storage.sqlite_store import SqliteStore
from storage.event_store import EventStore
from storage.outbox_store import OutboxStore
from events.event_writer import EventWriter
from monitoring.pipeline_metrics import MetricsRegistry
from monitoring.system_monitor import SystemMonitor


logger = logging.getLogger("ceravis")


def lan_urls() -> list[str]:
    """Best-effort LAN addresses the console is reachable on, for logging."""
    from common.net import lan_ip
    from serve import lan_url
    urls = []
    ip = lan_ip()
    if ip:
        urls.append(lan_url(ip))
    try:
        urls.append(lan_url(f"{socket.gethostname()}.local"))
    except Exception:
        pass
    return urls


class Pipeline:
    """Owns the whole runtime graph. `start()` builds + starts everything,
    `attach(state)` publishes the shared objects to app.state, `stop()` tears it
    down in reverse dependency order."""

    def __init__(self) -> None:
        self._state: dict = {}          # exposed on app.state
        self._shutdown: list = []       # runners stopped (in order) on shutdown
        self._camera_manager = None
        self._system_monitor = None
        self._sqlite_store = None
        self._mediamtx = None

    # ---- lifecycle ---------------------------------------------------
    def start(self) -> None:
        # ---- media backbone (MediaMTX child process) ----------------
        # Starts FIRST: it owns every camera connection and re-serves the
        # compressed stream to ingestion / live view / the recorder. If the
        # binary is missing, everything below falls back to direct reads.
        mediamtx = None
        via_mediamtx = False
        try:
            from livestream.mediamtx_supervisor import MediaMTXSupervisor
            mediamtx = MediaMTXSupervisor()
            mediamtx.start()
            if mediamtx.available:
                via_mediamtx = mediamtx.wait_ready()
                if not via_mediamtx:
                    logger.warning("MediaMTX API not ready — direct camera reads")
        except Exception:
            logger.exception("MediaMTX supervisor disabled")
        self._mediamtx = mediamtx

        # ---- ingestion ---------------------------------------------
        camera_manager = CameraManager(via_mediamtx=via_mediamtx)
        camera_manager.start_all()
        self._camera_manager = camera_manager
        frames = camera_manager.frame_buffer

        # ---- night vision (which cameras are on infrared) ------------
        # The ONE owner of each camera's colour/infrared state; the rules and
        # the API read it (ingestion/illumination.py). Not
        # started = every camera reads as colour = the daytime behaviour.
        illumination_monitor = None
        if settings.illumination_enabled:
            try:
                from ingestion.illumination import IlluminationMonitor
                illumination_monitor = IlluminationMonitor(frames)
                illumination_monitor.start()
            except Exception:
                logger.exception("Night-vision monitor disabled — every camera "
                                 "treated as colour")

        # ---- buffers (always on) -----------------------------------
        detection_buffer = DetectionBuffer()
        # The recorder's own copy of every detection: it keeps arriving with
        # the AI switched off, so recordings follow people either way.
        presence_buffer = DetectionBuffer()
        track_buffer = TrackBuffer()
        pose_buffer = PoseBuffer()
        posture_buffer = PostureBuffer()

        # ---- monitoring --------------------------------------------
        metrics_registry = MetricsRegistry()
        system_monitor = SystemMonitor(metrics_registry)
        system_monitor.start()
        self._system_monitor = system_monitor

        # ---- detection (ALL cameras: person presence -> recording + AI) --
        # Detection is the cheap presence signal and runs on EVERY camera, so
        # person-triggered recording covers the whole home, and tracking, pose
        # and the rules follow everyone it finds. The AI switch stops only the
        # AI's chain: the recorder's copy keeps coming (owner, 2026-11-30).
        detection_runner = DetectionRunner(
            frame_buffer=frames, detection_buffer=detection_buffer,
            metrics_registry=metrics_registry, presence_buffer=presence_buffer)
        try:
            detection_runner.start()
        except Exception:
            logger.exception("DetectionRunner failed to start")

        # ---- person-triggered recording (MediaMTX fMP4 segments) ----
        # Started UNCONDITIONALLY. It used to be gated on `via_mediamtx`, a
        # ONE-SHOT boot decision: a MediaMTX that was merely LATE (a slow start
        # behind the engine-building ExecStartPre, a port briefly in use, a
        # crash-loop that later succeeded) left recording dead until someone
        # restarted the service, with nothing on screen to say why. The
        # controller now watches the backbone itself and idles quietly until it
        # answers, so recording recovers on its own.
        recording_controller = None
        try:
            from recording.controller import RecordingController
            recording_controller = RecordingController(
                presence_buffer, frame_buffer=frames)
            recording_controller.start()
        except Exception:
            logger.exception("RecordingController disabled")

        # ---- tracking (clean-room BoT-SORT on box movement, everyone) ----
        tracking_runner = None
        try:
            from tracking.tracking_runner import TrackingRunner
            tracking_runner = TrackingRunner(
                detection_buffer, track_buffer, metrics_registry=metrics_registry)
            tracking_runner.start()
        except Exception:
            logger.exception("TrackingRunner disabled")

        # ---- pose + posture ----------------------------------------
        pose_runner = None
        posture_tracker = None
        try:
            from pose.pose_runner import PoseRunner
            pose_runner = PoseRunner(
                frame_buffer=frames, pose_buffer=pose_buffer,
                track_buffer=track_buffer, posture_buffer=posture_buffer,
                metrics_registry=metrics_registry)
            pose_runner.start()
            posture_tracker = pose_runner.posture_tracker
        except Exception:
            logger.exception("PoseRunner disabled")

        # ---- events + storage --------------------------------------
        event_bus = EventBus()
        sqlite_store = SqliteStore(settings.sqlite_path)
        self._sqlite_store = sqlite_store
        event_store = EventStore(sqlite_store)
        event_writer = EventWriter(event_bus, event_store)
        event_writer.start()

        # ---- rules (posture-aware) ---------------------------------
        rule_engine = None
        event_enricher = None
        if posture_tracker is not None:
            try:
                from rules.rule_engine import RuleEngine
                from rules.rule_context import RuleContext
                from events.event_enricher import EventEnricher
                ctx = RuleContext(
                    frames=frames, detections=detection_buffer, tracks=track_buffer,
                    poses=pose_buffer, postures=posture_buffer,
                    posture_tracker=posture_tracker)
                event_enricher = EventEnricher()
                rule_engine = RuleEngine(ctx, event_bus, enricher=event_enricher)
                rule_engine.start()
            except Exception:
                logger.exception("RuleEngine disabled")

        # ---- cloud forward (falls, no-motion -> saveAlert/saveSnapshot; a fall's
        # clip -> saveSnapshotVideo) ----
        # Two halves of ONE path: the publisher decides what to send; the sender
        # sends it live at once and keeps on the SSD only what fails, sending
        # that as soon as any app-server call is answered again.
        outbox = None
        outbox_sender = None
        cloud_alert_publisher = None
        # The app-server key is a systemd credential (setup/install_api_key.sh).
        # Without it
        # every upload just waits in the queue, so say it once, loudly, here
        # (and /system/status keeps saying it).
        try:
            from integration.ceravis_api import api_key_problem
            key_problem = api_key_problem()
            if key_problem:
                logger.error("Cloud: %s", key_problem)
        except Exception:
            logger.exception("app-server API key check failed")
        try:
            from integration.outbox_sender import OutboxSender
            outbox = OutboxStore(sqlite_store)
            outbox_sender = OutboxSender(outbox)
            outbox_sender.start()
        except Exception:
            logger.exception("Cloud outbox disabled — alerts will NOT reach "
                             "the app server")
        # Camera start/stop -> the app server, on its OWN best-effort reporter,
        # NOT the outbox: a notification must never be able to hold up an alarm
        # (see integration/recording_events). /recordings/status is the
        # authoritative state, so a dropped event costs nothing. Without this
        # the recorder is unchanged and simply reports nothing.
        recording_events = None
        if recording_controller is not None:
            try:
                from integration.recording_events import RecordingEventReporter
                recording_events = RecordingEventReporter()
                recording_events.start()
                recording_controller.set_event_sink(recording_events)
            except Exception:
                logger.exception("recording-event reporter disabled")
        if outbox_sender is not None:
            try:
                from alerts.cloud_alert_publisher import CloudAlertPublisher
                cloud_alert_publisher = CloudAlertPublisher(event_bus,
                                                            outbox_sender)
                cloud_alert_publisher.start()
            except Exception:
                logger.exception("CloudAlertPublisher disabled")

        # ---- device status heartbeat (edge -> app server presence) ----
        # A tiny periodic POST: "this device is alive" + which cameras are
        # ingesting. Independent, additive and best-effort — see
        # integration.status_reporter. Never blocks or affects the pipeline.
        status_reporter = None
        try:
            from integration.status_reporter import StatusReporter
            status_reporter = StatusReporter()
            status_reporter.start()
        except Exception:
            logger.exception("StatusReporter disabled")

        # ---- expose to the API layer -------------------------------
        self._state = {
            "camera_manager": camera_manager,
            "detection_buffer": detection_buffer,
            "detection_runner": detection_runner,
            "track_buffer": track_buffer,
            "pose_buffer": pose_buffer,
            "posture_buffer": posture_buffer,
            "event_bus": event_bus,
            "event_store": event_store,
            "event_enricher": event_enricher,
            "metrics_registry": metrics_registry,
            "system_monitor": system_monitor,
            "mediamtx_active": via_mediamtx,
            "mediamtx": mediamtx,          # its uptime and restarts, for /system/health
            "recording_controller": recording_controller,
            "rule_engine": rule_engine,   # its stillness rule keeps the live verdict
            "outbox": outbox,
        }
        # stopped in this order on shutdown (reverse of dependency). The
        # recording controller goes first so open segments are closed while
        # MediaMTX is still up; MediaMTX itself stops last (see stop()).
        # The publisher stops before the sender, so nothing new is raised while
        # the sender stops; whatever was not sent is kept on disk and goes out
        # on the next start.
        self._shutdown = [
            status_reporter, recording_controller, recording_events,
            cloud_alert_publisher,
            outbox_sender, rule_engine, event_writer,
            pose_runner, tracking_runner, detection_runner, illumination_monitor,
        ]

        for url in lan_urls():
            logger.info("CERAVIS reachable at %s", url)

    def attach(self, state) -> None:
        for key, value in self._state.items():
            setattr(state, key, value)

    def stop(self) -> None:
        for runner in self._shutdown:
            if runner is None:
                continue
            try:
                runner.stop()
                runner.join(timeout=5)
            except Exception:
                logger.exception("clean shutdown failed")
        if self._system_monitor:
            self._system_monitor.stop()
        if self._camera_manager:
            self._camera_manager.stop_all()
        if self._mediamtx:
            self._mediamtx.stop()
        if self._sqlite_store:
            self._sqlite_store.close()
        logger.info("CERAVIS edge stopped")
