from __future__ import annotations

import logging
import threading
import time

from common.crops import crop_person
from common.freshness import TRACK_FRESH_SECS, is_fresh
from config.settings import settings
from ingestion.frame_buffer import FrameBuffer
from pose.pose_buffer import PoseBuffer
from pose.pose_schema import Keypoint, PoseEstimation, PoseResult
from pose.posture_buffer import PostureBuffer, PostureRecord
from pose.posture_classifier import PostureTracker
from pose.yolo_pose import YOLOPose
from tracking.track_buffer import TrackBuffer


logger = logging.getLogger("pose")


def _kp_box(pose: PoseEstimation):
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


def _box(track) -> tuple[float, float, float, float]:
    b = track.bbox
    return (b.x1, b.y1, b.x2, b.y2)


def _overlaps(a, b) -> bool:
    return min(a[2], b[2]) > max(a[0], b[0]) and min(a[3], b[3]) > max(a[1], b[1])


def _pair(skeletons: list[PoseEstimation], people) -> list[tuple[int, int]]:
    pairs = []
    for i, pose in enumerate(skeletons):
        pbox = _kp_box(pose)
        if pbox is None:
            continue
        for p in people:
            fit = _iou(pbox, _box(p))
            if fit >= settings.pose_match_min_iou:
                pairs.append((fit, i, p.track_id))
    used_s, used_p, out = set(), set(), []
    for _fit, i, tid in sorted(pairs, reverse=True):
        if i not in used_s and tid not in used_p:
            used_s.add(i)
            used_p.add(tid)
            out.append((i, tid))
    return out


class PoseRunner:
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
        self._metrics = (
            metrics_registry.get_or_create("pose") if metrics_registry else None
        )
        self._estimator: YOLOPose | None = None
        self._running = False
        self._thread: threading.Thread | None = None
        self._last_seen: dict[str, int] = {}
        self._posed_at: dict[tuple[str, int], float] = {}
        self._skeletons: dict[str, dict[int, PoseEstimation]] = {}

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
                continue
            if not is_fresh(track_result.timestamp, fd.timestamp, TRACK_FRESH_SECS):
                continue
            self._last_seen[camera_id] = fd.frame_id
            self._pose_people(camera_id, fd, track_result.tracks)

    def _pose_people(self, camera_id: str, fd, people) -> None:
        if max(fd.width, fd.height) < settings.pose_crop_min_scale * settings.pose_input_size:
            self._pose_whole(camera_id, fd, people)
            return
        now = time.monotonic()
        rate = min(settings.pose_person_fps, settings.pose_fps / len(people))
        gap = 1.0 / rate - 0.5 / settings.pose_fps
        last = lambda p: self._posed_at.get((camera_id, p.track_id), 0.0)  # noqa: E731
        due = sorted((p for p in people if now - last(p) >= gap), key=last)
        filed = self._skeletons.setdefault(camera_id, {})
        for person in due:
            self._posed_at[(camera_id, person.track_id)] = now
            pose = self._pose_person(camera_id, fd, person, people)
            if pose is not None:
                filed[person.track_id] = pose
                self._classify(camera_id, person.track_id, pose, frame_h=fd.height, frame_w=fd.width)
        here = {p.track_id for p in people}
        for tid in [t for t in filed if t not in here]:
            del filed[tid]
        for key in [k for k in self._posed_at if k[0] == camera_id and k[1] not in here]:
            del self._posed_at[key]
        if due:
            self._poses.update(PoseResult(camera_id=camera_id, frame_id=fd.frame_id,
                                          timestamp=fd.timestamp,
                                          poses=list(filed.values())))

    def _pose_whole(self, camera_id: str, fd, people) -> None:
        result = self._infer(camera_id, fd, fd.image)
        filed = []
        for i, tid in _pair(result.poses, people):
            pose = result.poses[i].model_copy(update={"track_id": tid})
            filed.append(pose)
            self._classify(camera_id, tid, pose, frame_h=fd.height, frame_w=fd.width)
        self._skeletons[camera_id] = {p.track_id: p for p in filed}
        self._poses.update(result.model_copy(update={"poses": filed}))

    def _infer(self, camera_id: str, fd, image):
        t = time.perf_counter()
        result = self._estimator.estimate(
            frame=image, camera_id=camera_id,
            frame_id=fd.frame_id, timestamp=fd.timestamp,
        )
        if self._metrics:
            self._metrics.record(time.perf_counter() - t)
        return result

    def _pose_person(self, camera_id: str, fd, person, people) -> PoseEstimation | None:
        b = person.bbox
        crop, ox, oy = crop_person(fd.image, b.x1, b.y1, b.x2, b.y2,
                                   settings.pose_crop_padding_frac)
        if crop.size == 0:
            return None
        result = self._infer(camera_id, fd, crop)
        if not result.poses:
            return None
        skeletons = [self._shift(p, ox, oy) for p in result.poses]
        region = (ox, oy, ox + crop.shape[1], oy + crop.shape[0])
        near = [p for p in people if _overlaps(region, _box(p))]
        for i, tid in _pair(skeletons, near):
            if tid == person.track_id:
                return skeletons[i].model_copy(update={"track_id": tid})
        return None

    @staticmethod
    def _shift(pose: PoseEstimation, ox: int, oy: int) -> PoseEstimation:
        return pose.model_copy(update={"keypoints": [
            Keypoint(x=k.x + ox, y=k.y + oy, confidence=k.confidence)
            for k in pose.keypoints]})

    def _classify(self, camera_id: str, track_id: int,
                  pose: PoseEstimation, frame_h: int = 0, frame_w: int = 0) -> None:
        res = self._tracker.update(camera_id, track_id, pose,
                                   frame_h=frame_h, frame_w=frame_w)
        self._postures.update(
            PostureRecord(
                camera_id=camera_id, track_id=track_id,
                posture=res.posture, confidence=res.confidence,
                timestamp=pose.timestamp,
                torso_angle_deg=res.torso_angle_deg,
                knee_angle_deg=res.avg_knee_angle_deg,
            )
        )
