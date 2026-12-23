from __future__ import annotations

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
    def __init__(self) -> None:
        self._state: dict = {}
        self._shutdown: list = []
        self._camera_manager = None
        self._system_monitor = None
        self._sqlite_store = None
        self._mediamtx = None

    def start(self) -> None:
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

        camera_manager = CameraManager(via_mediamtx=via_mediamtx)
        camera_manager.start_all()
        self._camera_manager = camera_manager
        frames = camera_manager.frame_buffer

        illumination_monitor = None
        if settings.illumination_enabled:
            try:
                from ingestion.illumination import IlluminationMonitor
                illumination_monitor = IlluminationMonitor(frames)
                illumination_monitor.start()
            except Exception:
                logger.exception("Night-vision monitor disabled — every camera "
                                 "treated as colour")

        detection_buffer = DetectionBuffer()
        presence_buffer = DetectionBuffer()
        track_buffer = TrackBuffer()
        pose_buffer = PoseBuffer()
        posture_buffer = PostureBuffer()

        metrics_registry = MetricsRegistry()
        system_monitor = SystemMonitor(metrics_registry)
        system_monitor.start()
        self._system_monitor = system_monitor

        detection_runner = DetectionRunner(
            frame_buffer=frames, detection_buffer=detection_buffer,
            metrics_registry=metrics_registry, presence_buffer=presence_buffer)
        try:
            detection_runner.start()
        except Exception:
            logger.exception("DetectionRunner failed to start")

        recording_controller = None
        try:
            from recording.controller import RecordingController
            recording_controller = RecordingController(
                presence_buffer, frame_buffer=frames)
            recording_controller.start()
        except Exception:
            logger.exception("RecordingController disabled")

        tracking_runner = None
        try:
            from tracking.tracking_runner import TrackingRunner
            tracking_runner = TrackingRunner(
                detection_buffer, track_buffer, metrics_registry=metrics_registry)
            tracking_runner.start()
        except Exception:
            logger.exception("TrackingRunner disabled")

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

        event_bus = EventBus()
        sqlite_store = SqliteStore(settings.sqlite_path)
        self._sqlite_store = sqlite_store
        event_store = EventStore(sqlite_store)
        event_writer = EventWriter(event_bus, event_store)
        event_writer.start()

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

        outbox = None
        outbox_sender = None
        cloud_alert_publisher = None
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

        status_reporter = None
        try:
            from integration.status_reporter import StatusReporter
            status_reporter = StatusReporter()
            status_reporter.start()
        except Exception:
            logger.exception("StatusReporter disabled")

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
            "mediamtx": mediamtx,
            "recording_controller": recording_controller,
            "rule_engine": rule_engine,
            "outbox": outbox,
        }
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
