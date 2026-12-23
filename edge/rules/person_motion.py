from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from collections import deque

import numpy as np

from config.settings import settings

try:
    import cv2
    _HAVE_CV2 = True
except ImportError:                                  # pragma: no cover
    cv2 = None                                       # type: ignore
    _HAVE_CV2 = False


logger = logging.getLogger("rules.motion")

_L_SH, _R_SH, _L_HIP, _R_HIP = 5, 6, 11, 12


@dataclass(frozen=True, slots=True)
class MotionVerdict:
    moving: bool
    reason: str
    still_secs: float
    moved_joints: int | None = None
    pixel_diff: float | None = None
    pixel_thresh: float | None = None
    pose_ready: bool = False
    pixel_ready: bool = False


class PersonMotionDetector:
    def __init__(self) -> None:
        self._cam: str | None = None
        self._still_accum: float = 0.0
        self._last_tick: datetime | None = None
        self._warned_no_pixels = False

        self._recent: deque = deque(maxlen=max(1, settings.pose_still_window))
        self._anchor: np.ndarray | None = None

        self._roi: tuple[int, int, int, int] | None = None
        self._ref_sig: np.ndarray | None = None
        self._mad_hist: deque = deque(maxlen=max(8, settings.pixel_noise_window))
        self._last_thr: float | None = None

        self._window: deque = deque(maxlen=max(1, settings.motion_confirm_n))

        self._scene_epoch: int | None = None

    def reset(self) -> None:
        self._cam = None
        self._still_accum = 0.0
        self._last_tick = None
        self._recent.clear()
        self._anchor = None
        self._roi = None
        self._ref_sig = None
        self._window.clear()
        self._scene_epoch = None

    def update(self, camera_id: str, keypoints, bbox, frame, now: datetime,
               scene_epoch: int | None = None) -> MotionVerdict:
        if camera_id != self._cam:
            self.reset()
            self._cam = camera_id
        if scene_epoch is not None:
            if self._scene_epoch is not None and scene_epoch != self._scene_epoch:
                self._relearn_scene()
            self._scene_epoch = scene_epoch
        dt = 0.0 if self._last_tick is None else max(
            0.0, (now - self._last_tick).total_seconds())
        self._last_tick = now

        moved_joints, pose_moved, pose_ready = self._pose_channel(keypoints, bbox)
        pixel_diff, pixel_moved, pixel_ready = self._pixel_channel(frame, bbox)

        raw_moving = bool(pose_moved or pixel_moved)
        self._window.append(1 if raw_moving else 0)
        confirmed = sum(self._window) >= settings.motion_confirm_m

        if confirmed:
            reason = ("pixels" if pixel_moved else "") + \
                     ("+pose" if pixel_moved and pose_moved else
                      ("pose" if pose_moved else ""))
            self._reanchor(now)
            return MotionVerdict(
                moving=True, reason=f"moved ({reason or 'fused'})", still_secs=0.0,
                moved_joints=moved_joints, pixel_diff=pixel_diff,
                pixel_thresh=self._last_thr,
                pose_ready=pose_ready, pixel_ready=pixel_ready)

        if settings.pixel_still_enabled and not pixel_ready:
            if not self._warned_no_pixels:
                logger.warning(
                    "stillness: pixel channel unavailable (no frame, or ROI "
                    "under %dpx) — no_motion HELD. Pose alone cannot rule out "
                    "hand movement, so no critical alert will be raised.",
                    settings.pixel_still_min_roi_px)
                self._warned_no_pixels = True
            return MotionVerdict(
                moving=False, reason="pixel channel unavailable (holding)",
                still_secs=self._still_accum, moved_joints=moved_joints,
                pixel_diff=pixel_diff, pose_ready=pose_ready, pixel_ready=False)
        self._warned_no_pixels = False

        if not (pose_ready or pixel_ready):
            return MotionVerdict(
                moving=False, reason="no usable signal (holding)",
                still_secs=self._still_accum, moved_joints=moved_joints,
                pixel_diff=pixel_diff, pose_ready=False, pixel_ready=False)

        self._still_accum += dt
        return MotionVerdict(
            moving=False, reason="still", still_secs=self._still_accum,
            moved_joints=moved_joints, pixel_diff=pixel_diff,
            pixel_thresh=self._last_thr, pose_ready=pose_ready,
            pixel_ready=pixel_ready)

    def _relearn_scene(self) -> None:
        logger.info("stillness: camera switched colour/infrared — pixel channel "
                    "re-learning the scene (no_motion clock held at %.0fs)",
                    self._still_accum)
        self._ref_sig = None
        self._mad_hist.clear()
        self._window.clear()

    def _pose_channel(self, keypoints, bbox):
        arr = self._to_array(keypoints)
        if arr is None:
            return None, False, False
        self._recent.append(arr)
        need = max(1, settings.pose_still_window)
        if len(self._recent) < need:
            return None, False, False

        current = self._median_pose()
        if self._anchor is None:
            self._anchor = current
            return 0, False, True

        scale = self._scale(current, bbox)
        base = scale * settings.pose_move_frac
        k = settings.pose_still_conf_weight
        moved = 0
        for i in range(current.shape[0]):
            c_conf, a_conf = current[i, 2], self._anchor[i, 2]
            if c_conf < settings.pose_still_min_conf or \
                    a_conf < settings.pose_still_min_conf:
                continue
            d = float(np.hypot(current[i, 0] - self._anchor[i, 0],
                               current[i, 1] - self._anchor[i, 1]))
            if d > base * (1.0 + k * (1.0 - float(c_conf))):
                moved += 1
        return moved, moved >= settings.pose_still_min_joints, True

    def _median_pose(self) -> np.ndarray:
        stack = np.stack(list(self._recent), axis=0)
        return np.median(stack, axis=0)

    @staticmethod
    def _to_array(keypoints) -> np.ndarray | None:
        if not keypoints or len(keypoints) < 17:
            return None
        return np.asarray([[k.x, k.y, k.confidence] for k in keypoints],
                          dtype=np.float32)

    @staticmethod
    def _scale(pose: np.ndarray, bbox) -> float:
        floor = 1.0
        if bbox is not None:
            h = float(getattr(bbox, "height", 0.0) or 0.0)
            floor = max(floor, h * settings.pose_still_scale_bbox_frac)
        conf_ok = (pose[[_L_SH, _R_SH, _L_HIP, _R_HIP], 2] >=
                   settings.pose_still_min_conf).all()
        if conf_ok:
            sh = (pose[_L_SH, :2] + pose[_R_SH, :2]) / 2.0
            hp = (pose[_L_HIP, :2] + pose[_R_HIP, :2]) / 2.0
            torso = float(np.hypot(*(sh - hp)))
            return max(torso, floor)
        return floor

    def _pixel_channel(self, frame, bbox):
        if not settings.pixel_still_enabled or not _HAVE_CV2 or frame is None:
            return None, False, False
        if self._roi is None:
            roi = self._roi_from_bbox(bbox, frame)
            if roi is None:
                return None, False, False
            sig = self._signature(frame, roi)
            if sig is None:
                return None, False, False
            self._roi, self._ref_sig = roi, sig
            return 0.0, False, True

        sig = self._signature(frame, self._roi)
        if sig is not None and self._ref_sig is None:
            self._ref_sig = sig
            return None, False, False
        if sig is None or self._ref_sig is None or sig.shape != self._ref_sig.shape:
            return None, False, False
        mad = float(np.mean(np.abs(sig - self._ref_sig)))

        self._mad_hist.append(mad)
        if len(self._mad_hist) < settings.pixel_noise_min_samples:
            self._last_thr = None
            return mad, False, False
        floor = float(np.percentile(np.asarray(self._mad_hist), 20.0))
        thr = max(settings.pixel_move_thresh, floor * settings.pixel_move_ratio)
        self._last_thr = thr
        return mad, mad > thr, True

    @staticmethod
    def _roi_from_bbox(bbox, frame) -> tuple[int, int, int, int] | None:
        if bbox is None:
            return None
        h, w = frame.shape[:2]
        pad = settings.pixel_still_pad_frac
        bw = float(bbox.x2 - bbox.x1)
        bh = float(bbox.y2 - bbox.y1)
        x1 = int(max(0, bbox.x1 - bw * pad))
        y1 = int(max(0, bbox.y1 - bh * pad))
        x2 = int(min(w, bbox.x2 + bw * pad))
        y2 = int(min(h, bbox.y2 + bh * pad))
        m = settings.pixel_still_min_roi_px
        if x2 - x1 < m or y2 - y1 < m:
            return None
        return x1, y1, x2, y2

    @staticmethod
    def _signature(frame, roi) -> np.ndarray | None:
        x1, y1, x2, y2 = roi
        h, w = frame.shape[:2]
        if x2 > w or y2 > h or x2 <= x1 or y2 <= y1:
            return None
        crop = frame[y1:y2, x1:x2]
        if crop.size == 0:
            return None
        if crop.ndim == 3:
            crop = cv2.cvtColor(crop, cv2.COLOR_BGR2GRAY)
        n = max(8, int(settings.pixel_still_size))
        s = cv2.resize(crop.astype(np.float32), (n, n),
                       interpolation=cv2.INTER_AREA)
        s = cv2.GaussianBlur(s, (3, 3), 0)
        return (s - s.mean()) / (s.std() + 1e-6)

    def _reanchor(self, now: datetime) -> None:
        self._still_accum = 0.0
        self._anchor = None
        self._recent.clear()
        self._roi = None
        self._ref_sig = None
        self._window.clear()
