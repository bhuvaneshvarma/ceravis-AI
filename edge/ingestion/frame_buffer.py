from __future__ import annotations

from datetime import datetime
from threading import RLock

import numpy as np

from ingestion.frame_data import FrameData


class FrameBuffer:
    """
    Thread-safe latest-frame store.

    One slot per camera (drop-oldest semantics for free).
    Writers: RTSPReader threads.
    Readers: the AI runners (detection/tracking/pose) + snapshots.
    No viewer ever reads it — live video comes off MediaMTX over WebRTC.
    """

    __slots__ = ("_lock", "_latest_frames")

    def __init__(self) -> None:
        self._lock = RLock()
        self._latest_frames: dict[str, FrameData] = {}

    # ---- write -------------------------------------------------------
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

    # ---- read --------------------------------------------------------
    def get(self, camera_id: str) -> FrameData | None:
        with self._lock:
            return self._latest_frames.get(camera_id)

    def get_all_latest(self) -> dict[str, FrameData]:
        with self._lock:
            return dict(self._latest_frames)

    def clear(self, camera_id: str) -> None:
        with self._lock:
            self._latest_frames.pop(camera_id, None)
