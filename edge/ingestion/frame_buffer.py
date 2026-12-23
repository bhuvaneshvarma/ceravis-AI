from __future__ import annotations

from datetime import datetime
from threading import RLock

import numpy as np

from ingestion.frame_data import FrameData


class FrameBuffer:
    __slots__ = ("_lock", "_latest_frames")

    def __init__(self) -> None:
        self._lock = RLock()
        self._latest_frames: dict[str, FrameData] = {}

    def update(
        self,
        camera_id: str,
        frame: np.ndarray,
        frame_id: int,
        timestamp: datetime,
        fps: float,
    ) -> None:
        height, width = frame.shape[:2]
        frame_data = FrameData(
            camera_id=camera_id,
            image=frame,
            frame_id=frame_id,
            timestamp=timestamp,
            width=width,
            height=height,
            fps=fps,
        )
        with self._lock:
            self._latest_frames[camera_id] = frame_data

    def get(self, camera_id: str) -> FrameData | None:
        with self._lock:
            return self._latest_frames.get(camera_id)

    def get_all_latest(self) -> dict[str, FrameData]:
        with self._lock:
            return dict(self._latest_frames)

    def clear(self, camera_id: str) -> None:
        with self._lock:
            self._latest_frames.pop(camera_id, None)
