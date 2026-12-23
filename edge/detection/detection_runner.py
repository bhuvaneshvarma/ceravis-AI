from __future__ import annotations

import logging
import threading
import time
from datetime import datetime

from common import ai_switch
from common.zone_resolver import ZoneResolver
from config import scene_rules
from config.settings import settings
from detection.detection_buffer import DetectionBuffer
from detection.yolo_detector import YOLODetector
from ingestion.frame_buffer import FrameBuffer
from common import clock


logger = logging.getLogger("detection")

_COALESCE_SECS = 0.05


class DetectionRunner:
    def __init__(
        self,
        frame_buffer: FrameBuffer,
        detection_buffer: DetectionBuffer,
        metrics_registry=None,
        gate=None,
        presence_buffer: DetectionBuffer | None = None,
        presence_gate=None,
    ) -> None:
        self._frame_buffer = frame_buffer
        self._detection_buffer = detection_buffer
        self._gate = gate or ai_switch.running
        self._presence = presence_buffer
        self._presence_gate = presence_gate or ai_switch.recording
        self._watching = True
        self._zones = ZoneResolver()
        self._metrics = (
            metrics_registry.get_or_create("detection")
            if metrics_registry else None
        )

        self._detector: YOLODetector | None = None
        self._running = False
        self._thread: threading.Thread | None = None

        self._frames_processed = 0
        self._detections_generated = 0
        self._last_inference_time: datetime | None = None
        self._last_seen_frame: dict[str, int] = {}
        self._next_due: dict[str, float] = {}
        self._last_person: dict[str, float] = {}
        self._batching = True

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def frames_processed(self) -> int:
        return self._frames_processed

    @property
    def detections_generated(self) -> int:
        return self._detections_generated

    @property
    def last_inference_time(self) -> datetime | None:
        return self._last_inference_time

    def start(self) -> None:
        if self._running:
            return
        logger.info("Starting DetectionRunner")
        self._detector = YOLODetector()
        self._running = True
        self._thread = threading.Thread(
            target=self._run, daemon=True, name="detection-runner",
        )
        self._thread.start()

    def stop(self) -> None:
        logger.info("Stopping DetectionRunner")
        self._running = False

    def join(self, timeout: float | None = None) -> None:
        if self._thread:
            self._thread.join(timeout)

    def _run(self) -> None:
        while self._running:
            self._watching = self._gate()
            if not self._watching and not (self._presence is not None
                                           and self._presence_gate()):
                time.sleep(0.5)
                continue
            try:
                wait = self._process_all_frames()
            except Exception:
                logger.exception("Detection loop failure")
                wait = 0.1
            time.sleep(wait)

    def _interval(self, camera_id: str, now: float) -> float:
        active = (now - self._last_person.get(camera_id, -1e9)
                  <= settings.detection_active_hold_secs)
        fps = settings.detection_fps if active else settings.detection_idle_fps
        return 1.0 / max(0.1, fps)

    def _process_all_frames(self) -> float:
        assert self._detector is not None
        frames = self._frame_buffer.get_all_latest()
        if not frames:
            return 0.1
        now = time.monotonic()
        size = max(1, self._detector.max_batch) if self._batching else 1
        early = min(_COALESCE_SECS, 0.5 / max(0.1, settings.detection_fps)) if size > 1 else 0.0
        due = []
        for camera_id, fd in frames.items():
            if now < self._next_due.get(camera_id, 0.0):
                continue
            if self._last_seen_frame.get(camera_id) == fd.frame_id:
                continue
            due.append(fd)
        if due and early:
            due += [fd for camera_id, fd in frames.items()
                    if fd not in due
                    and 0 < self._next_due.get(camera_id, 0.0) - now <= early
                    and self._last_seen_frame.get(camera_id) != fd.frame_id]
        for fd in due:
            self._last_seen_frame[fd.camera_id] = fd.frame_id
        for start in range(0, len(due), size):
            self._detect_group(due[start:start + size])
        now = time.monotonic()
        due = min((self._next_due.get(c, now) for c in frames), default=now)
        return min(0.1, max(0.01, due - now))

    def _detect_group(self, group) -> None:
        try:
            t = time.perf_counter()
            results = self._detector.detect_batch(
                [(fd.image, fd.camera_id, fd.frame_id, fd.timestamp) for fd in group])
            per_frame = (time.perf_counter() - t) / len(group)
        except Exception:
            if len(group) == 1:
                logger.exception("Detection failed camera=%s", group[0].camera_id)
                self._schedule(group[0].camera_id, False)
                return
            logger.exception("Batched detection failed — detecting one camera at a "
                             "time from now on")
            self._batching = False
            for fd in group:
                self._detect_group([fd])
            return
        for fd, result in zip(group, results):
            if self._metrics:
                self._metrics.record(per_frame)
            result = self._drop_excluded(result)
            if self._presence is not None:
                self._presence.update(result)
            if self._watching:
                self._detection_buffer.update(result)
            self._frames_processed += 1
            self._detections_generated += len(result.detections)
            self._last_inference_time = clock.now()
            self._schedule(fd.camera_id, bool(result.detections))

    def _schedule(self, camera_id: str, person: bool) -> None:
        done = time.monotonic()
        if person:
            self._last_person[camera_id] = done
        self._next_due[camera_id] = done + self._interval(camera_id, done)

    def _drop_excluded(self, result):
        bar = scene_rules.for_camera(result.camera_id).detection_confidence_threshold
        kept, weak = [], []
        for d in result.detections:
            if self._zones.excludes(result.camera_id, d.bbox.x1, d.bbox.y1,
                                    d.bbox.x2, d.bbox.y2):
                continue
            if d.confidence >= bar:
                kept.append(d)
            elif settings.tracker_continue_low and d.confidence >= settings.tracker_low_thresh:
                weak.append(d)
        if len(kept) != len(result.detections):
            result.detections = kept
        result.weak = weak
        return result
