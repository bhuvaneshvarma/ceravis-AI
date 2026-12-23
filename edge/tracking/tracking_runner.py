from __future__ import annotations

import logging
import threading
import time

import numpy as np

from config import scene_rules
from config.settings import settings
from detection.detection_buffer import DetectionBuffer
from detection.detection_schema import BoundingBox, DetectionClass
from tracking.botsort import BoTSORT
from tracking.track_buffer import TrackBuffer
from tracking.track_schema import Track, TrackResult


logger = logging.getLogger("tracking")


class TrackingRunner:
    def __init__(
        self,
        detection_buffer: DetectionBuffer,
        track_buffer: TrackBuffer,
        metrics_registry=None,
    ) -> None:
        self._detections = detection_buffer
        self._tracks = track_buffer
        self._trackers: dict[str, BoTSORT] = {}
        self._last_seen_frame: dict[str, int] = {}
        self._running = False
        self._thread: threading.Thread | None = None

    @property
    def is_running(self) -> bool:
        return self._running

    def start(self) -> None:
        if self._running:
            return
        logger.info("Tracking: BoT-SORT on box movement, every camera")
        self._running = True
        self._thread = threading.Thread(
            target=self._run, daemon=True, name="tracking-runner",
        )
        self._thread.start()

    def stop(self) -> None:
        self._running = False

    def join(self, timeout: float | None = None) -> None:
        if self._thread:
            self._thread.join(timeout)

    def _tracker(self, camera_id: str) -> BoTSORT:
        if camera_id not in self._trackers:
            self._trackers[camera_id] = BoTSORT(
                track_high_thresh=settings.tracker_high_thresh,
                track_low_thresh=settings.tracker_low_thresh,
                new_track_thresh=settings.tracker_new_track_thresh,
                match_thresh=settings.tracker_match_thresh,
                lost_secs=settings.tracker_lost_secs,
                persist_frames=settings.tracker_persist_frames,
                down_reach=settings.tracker_down_reach,
                down_lost_secs=settings.tracker_down_lost_secs,
            )
        return self._trackers[camera_id]

    def _run(self) -> None:
        interval = 1.0 / settings.detection_fps
        while self._running:
            t0 = time.perf_counter()
            try:
                self._tick()
            except Exception:
                logger.exception("tracking tick failed")
            sleep = interval - (time.perf_counter() - t0)
            if sleep > 0:
                time.sleep(sleep)

    def _tick(self) -> None:
        for camera_id, det_result in self._detections.get_all().items():
            if self._last_seen_frame.get(camera_id) == det_result.frame_id:
                continue
            self._last_seen_frame[camera_id] = det_result.frame_id

            persons = [d for d in det_result.detections + det_result.weak
                       if d.class_name == DetectionClass.PERSON]
            if not persons:
                if camera_id in self._trackers:
                    self._trackers[camera_id].update(
                        np.zeros((0, 4), np.float32), np.zeros(0, np.float32))
                self._tracks.update(TrackResult(
                    camera_id=camera_id, frame_id=det_result.frame_id,
                    timestamp=det_result.timestamp, tracks=[]))
                continue

            dets_xywh = np.array(
                [[(d.bbox.x1 + d.bbox.x2) / 2.0, (d.bbox.y1 + d.bbox.y2) / 2.0,
                  d.bbox.width, d.bbox.height] for d in persons], dtype=np.float32)
            scores = np.array([d.confidence for d in persons], dtype=np.float32)
            bar = scene_rules.for_camera(camera_id).detection_confidence_threshold
            stracks = self._tracker(camera_id).update(dets_xywh, scores, start_floor=bar)

            out: list[Track] = []
            for st in stracks:
                x1, y1, x2, y2 = st.xyxy
                out.append(Track(
                    track_id=int(st.track_id), camera_id=camera_id,
                    frame_id=det_result.frame_id, timestamp=det_result.timestamp,
                    bbox=BoundingBox(x1=float(x1), y1=float(y1),
                                     x2=float(x2), y2=float(y2)),
                    confidence=float(st.score), weak_born=st.weak_born,
                    unsure=st.score < bar))
            self._tracks.update(TrackResult(
                camera_id=camera_id, frame_id=det_result.frame_id,
                timestamp=det_result.timestamp, tracks=out))
