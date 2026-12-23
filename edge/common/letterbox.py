from __future__ import annotations

import cv2
import numpy as np

from config.settings import settings


def letterbox(frame: np.ndarray, size: int | tuple[int, int] = 640,
              color: int = 114) -> tuple[np.ndarray, float, int, int]:
    tw, th = (size, size) if isinstance(size, int) else size
    h, w = frame.shape[:2]
    r = min(th / h, tw / w)
    nw, nh = int(round(w * r)), int(round(h * r))
    area = r < 1.0 and settings.letterbox_interpolation == "area"
    resized = cv2.resize(frame, (nw, nh),
                         interpolation=cv2.INTER_AREA if area else cv2.INTER_LINEAR)
    canvas = np.full((th, tw, 3), color, dtype=np.uint8)
    dw, dh = (tw - nw) // 2, (th - nh) // 2
    canvas[dh:dh + nh, dw:dw + nw] = resized[..., :3]
    return canvas, r, dw, dh


def to_blob(canvas: np.ndarray) -> np.ndarray:
    blob = cv2.dnn.blobFromImage(canvas, 1.0 / 255.0, swapRB=True, crop=False)
    return np.ascontiguousarray(blob, dtype=np.float32)
