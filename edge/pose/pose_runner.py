from __future__ import annotations

import logging
import threading
import time

from common.floor_reference import FloorReference
from config.settings import settings
from ingestion.frame_buffer import FrameBuffer
from pose.pose_buffer import PoseBuffer
from pose.pose_schema import PoseEstimation
from pose.posture_buffer import PostureBuffer, PostureRecord
from pose.posture_classifier import PostureTracker
from pose.yolo_pose import YOLOPose
from tracking.track_buffer import TrackBuffer


logger = logging.getLogger("pose")


def _kp_box(pose: PoseEstimation):
    """The box around a skeleton's confident keypoints, or None."""
    xs = [k.x for k in pose.keypoints if k.confidence > 0.1]
    ys = [k.y for k in pose.keypoints if k.confidence > 0.1]
    return (min(xs), min(ys), max(xs), max(ys)) if xs and ys else None


def _iou(a, b) -> float:
    ax1, ay1, ax2, ay2 = a
    bx1, by1, bx2, by2 = b
    ix1, iy1 = max(ax1, bx1), max(ay1, by1)
    ix2, iy2 = min(ax2, bx2), min(ay2, by2)
    iw, ih = max(0.0, ix2 - ix1), max(0.0, iy2 - iy1)
    inter = iw * ih
    ua = (ax2 - ax1) * (ay2 - ay1) + (bx2 - bx1) * (by2 - by1) - inter
    return inter / ua if ua > 0 else 0.0


class PoseRunner:
    """
    Pose estimation @ settings.pose_fps for EVERY person on every camera.

    Idle gating: pose inference runs only for a camera that currently has
    tracked people, so an empty room costs nothing. Each frame is posed whole
    and every skeleton is matched to the track it fits best (one skeleton per
    person, one person per skeleton); the skeleton is then filed under that
    track, so each person's posture, fall machine and stillness read their
    own body points.
    """

    def __init__(
        self,
        frame_buffer: FrameBuffer,
        pose_buffer: PoseBuffer,
        track_buffer: TrackBuffer,
        posture_buffer: PostureBuffer,
        metrics_registry=None,
    ) -> None:
        self._frames = frame_buffer
        self._poses = pose_buffer
        self._tracks = track_buffer
        self._postures = posture_buffer
        self._tracker = PostureTracker()
        self._floor = FloorReference()         # scene-aware fall: ground reference
        self._metrics = (
            metrics_registry.get_or_create("pose") if metrics_registry else None
        )
        self._estimator: YOLOPose | None = None
        self._running = False
        self._thread: threading.Thread | None = None
        self._last_seen: dict[str, int] = {}

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def posture_tracker(self) -> PostureTracker:
        return self._tracker

    def start(self) -> None:
        if self._running:
            return
        try:
            self._estimator = YOLOPose()
        except Exception:
            logger.exception("PoseRunner disabled (engine missing)")
            return
        self._running = True
        self._thread = threading.Thread(
            target=self._run, daemon=True, name="pose-runner",
        )
        self._thread.start()

    def stop(self) -> None:
        self._running = False

    def join(self, timeout: float | None = None) -> None:
        if self._thread:
            self._thread.join(timeout)

    def _run(self) -> None:
        interval = 1.0 / settings.pose_fps
        while self._running:
            t0 = time.perf_counter()
            try:
                self._tick()
            except Exception:
                logger.exception("pose tick failed")
            sleep = interval - (time.perf_counter() - t0)
            if sleep > 0:
                time.sleep(sleep)

    def _tick(self) -> None:
        if self._estimator is None:
            return

        for camera_id, fd in self._frames.get_all_latest().items():
            if self._last_seen.get(camera_id) == fd.frame_id:
                continue

            track_result = self._tracks.get(camera_id)
            if track_result is None or not track_result.tracks:
                continue   # idle gate — nobody here, skip pose inference
            self._last_seen[camera_id] = fd.frame_id
            self._pose_frame(camera_id, fd, track_result)

    def _pose_frame(self, camera_id: str, fd, track_result) -> None:
        t = time.perf_counter()
        result = self._estimator.estimate(
            frame=fd.image, camera_id=camera_id,
            frame_id=fd.frame_id, timestamp=fd.timestamp,
        )
        if self._metrics:
            self._metrics.record(time.perf_counter() - t)

        # One skeleton per person and one person per skeleton: the best-
        # fitting pairs first. Two skeletons used to be able to land on the
        # same track, the second overwriting the first's posture.
        pairs = []
        for i, pose in enumerate(result.poses):
            pbox = _kp_box(pose)
            if pbox is None:
                continue
            for tr in track_result.tracks:
                iou = _iou(pbox, (tr.bbox.x1, tr.bbox.y1, tr.bbox.x2, tr.bbox.y2))
                if iou >= 0.2:
                    pairs.append((iou, i, tr.track_id))
        used_p, used_t = set(), set()
        matched: list[PoseEstimation] = []
        for iou, i, tid in sorted(pairs, reverse=True):
            if i in used_p or tid in used_t:
                continue
            used_p.add(i)
            used_t.add(tid)
            pose = result.poses[i].model_copy(update={"track_id": tid})
            matched.append(pose)
            self._classify(camera_id, tid, pose, frame_h=fd.height)
        # The buffer holds the skeletons that belong to someone, each filed
        # under its person (RuleContext.keypoints reads them by track).
        self._poses.update(result.model_copy(update={"poses": matched}))

    # ---- shared posture write ---------------------------------------
    def _classify(self, camera_id: str, track_id: int,
                  pose: PoseEstimation, frame_h: int = 0) -> None:
        # "low" = on/near the floor OR below nearby furniture height (table/
        # chair/bed) — the scene-aware fall cue.
        low_q = lambda x, y: self._floor.is_low(camera_id, x, y)  # noqa: E731
        res = self._tracker.update(camera_id, track_id, pose,
                                   floor_query=low_q, frame_h=frame_h)
        self._postures.update(
            PostureRecord(
                camera_id=camera_id, track_id=track_id,
                posture=res.posture, confidence=res.confidence,
                timestamp=pose.timestamp,
                torso_angle_deg=res.torso_angle_deg,
                knee_angle_deg=res.avg_knee_angle_deg,
            )
        )
