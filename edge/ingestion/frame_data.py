from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

import cv2
import numpy as np


@dataclass(slots=True)
class FrameData:
    camera_id: str

    image: np.ndarray

    frame_id: int

    timestamp: datetime

    width: int

    height: int

    fps: float

    _bgr: np.ndarray | None = None

    @property
    def frame(self) -> np.ndarray:
        if self._bgr is None:
            img = self.image
            self._bgr = (cv2.cvtColor(img, cv2.COLOR_BGRA2BGR)
                         if img.ndim == 3 and img.shape[2] == 4 else img)
        return self._bgr
