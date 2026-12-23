from __future__ import annotations

import logging
from datetime import datetime

import numpy as np

from common.letterbox import letterbox, to_blob
from config.settings import settings
from detection.trt_engine import TensorRTEngine
from pose.pose_schema import Keypoint, PoseEstimation, PoseResult


logger = logging.getLogger("pose")


class YOLOPose:
    NUM_KP = 17

    def __init__(self) -> None:
        self._input_size = settings.pose_input_size
        self._conf_thr = settings.pose_confidence_threshold
        self._engine = TensorRTEngine(settings.pose_model_path)
        logger.info("YOLOPose initialized")

    def estimate(
        self,
        frame: np.ndarray,
        camera_id: str,
        frame_id: int,
        timestamp: datetime,
    ) -> PoseResult:
        canvas, ratio, dw, dh = letterbox(frame, self._input_size)
        out = self._engine.infer(to_blob(canvas))
        if not out:
            return PoseResult(
                camera_id=camera_id, frame_id=frame_id,
                timestamp=timestamp, poses=[],
            )

        preds = out[0]
        if preds.ndim == 3:
            preds = preds[0]

        if preds.shape[0] in (56, 57) and preds.shape[1] > preds.shape[0]:
            preds = preds.T
        if preds.shape[-1] < 51 + 5:
            return PoseResult(
                camera_id=camera_id, frame_id=frame_id,
                timestamp=timestamp, poses=[],
            )
        kp_off = preds.shape[-1] - 3 * self.NUM_KP

        poses: list[PoseEstimation] = []
        for p in preds:
            conf = float(p[4])
            if conf < self._conf_thr:
                continue
            kps_flat = p[kp_off:]
            kps: list[Keypoint] = []
            for i in range(self.NUM_KP):
                kx, ky, kc = kps_flat[3 * i: 3 * i + 3]
                kps.append(
                    Keypoint(
                        x=float((kx - dw) / ratio),
                        y=float((ky - dh) / ratio),
                        confidence=float(kc),
                    )
                )
            poses.append(
                PoseEstimation(
                    track_id=None,
                    camera_id=camera_id,
                    frame_id=frame_id,
                    timestamp=timestamp,
                    keypoints=kps,
                )
            )
        return PoseResult(
            camera_id=camera_id,
            frame_id=frame_id,
            timestamp=timestamp,
            poses=poses,
        )
