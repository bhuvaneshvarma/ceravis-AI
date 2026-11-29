from __future__ import annotations

import cv2
import numpy as np

from config.settings import settings


def letterbox(frame: np.ndarray, size: int | tuple[int, int] = 640,
              color: int = 114) -> tuple[np.ndarray, float, int, int]:
    """
    Aspect-preserving resize + pad to the model's input (the preprocessing YOLO
    models are trained/exported with): `size` is a square side, or (width,
    height) for an engine built rectangular (640x384 fits a 16:9 frame with
    almost no padding). Squishing a 16:9 frame straight to 640x640 distorts
    people enough that detection scores collapse — hence letterbox.

    Shrinking uses settings.letterbox_interpolation ("linear", or "area", which
    averages the pixels a 4K frame loses instead of skipping them); enlarging
    (a small crop) is always linear — area would repeat pixels.

    Returns (canvas, ratio, pad_x, pad_y). Map a model-space point back to
    original-frame coords with:  x_orig = (x_model - pad_x) / ratio.

    A 4-channel BGRx frame (the hardware decoder's own output) is resized as
    it is and only the small result loses its fourth channel.
    """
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
    """Letterboxed BGR uint8 -> NCHW float32 0..1 RGB blob."""
    blob = cv2.dnn.blobFromImage(canvas, 1.0 / 255.0, swapRB=True, crop=False)
    return np.ascontiguousarray(blob, dtype=np.float32)
