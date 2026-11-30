#!/usr/bin/env python3
"""
How a frame goes into the detector — the options the model grid compares
(plan 1G-a / 1G-b), with today's behaviour unchanged by default.

  1. letterbox: square (today) and rectangular (640x384) inputs, the padding
     and the way back to frame coordinates;
  2. the resize method: "linear" by default, "area" when asked — and only when
     shrinking (enlarging a small crop stays linear);
  3. the detector takes its input size from the engine, square or rectangular;
  4. the POSE engine can serve as the detector: its 57-column end-to-end rows
     (box, score, class, 17 keypoints) are read as boxes.

Pure python + numpy + OpenCV; no TensorRT. Runs on the dev box:

    python tests/test_model_input.py
"""
from __future__ import annotations

import sys

from pathlib import Path

import cv2
import numpy as np

EDGE = Path(__file__).resolve().parents[1] / "edge"
sys.path.insert(0, str(EDGE))

from common import clock                                     # noqa: E402
from common import letterbox as lb                          # noqa: E402
from config.settings import settings                        # noqa: E402
from detection import yolo_detector                         # noqa: E402

FAILURES: list[str] = []


def check(label: str, cond: bool, detail: str = "") -> None:
    print(f"  {'ok  ' if cond else 'FAIL'}  {label}{('  — ' + detail) if detail else ''}")
    if not cond:
        FAILURES.append(label)


frame = np.zeros((1440, 2560, 3), np.uint8)
frame[700:740, 1260:1300] = 255                    # a white square at the centre

print("\n1. square and rectangular letterbox")
canvas, r, dw, dh = lb.letterbox(frame, 640)
check("square: 640x640, the 16:9 frame 640x360 with 140 px bands",
      canvas.shape == (640, 640, 3) and (dw, dh) == (0, 140) and abs(r - 0.25) < 1e-9,
      f"{canvas.shape} pad={dw},{dh} r={r}")
canvas, r, dw, dh = lb.letterbox(frame, (640, 384))
check("rectangular: 640 wide, 384 high, only 12 px bands",
      canvas.shape == (384, 640, 3) and (dw, dh) == (0, 12), f"{canvas.shape} pad={dw},{dh}")
ys, xs = np.nonzero(canvas[..., 0] > 128)
cx, cy = (xs.mean() - dw) / r, (ys.mean() - dh) / r
check("a point maps back to the frame", abs(cx - 1280) < 4 and abs(cy - 720) < 4,
      f"{cx:.1f},{cy:.1f}")

print("\n2. the resize method")
calls = []
real_resize = cv2.resize
lb.cv2 = type("cv", (), {"resize": staticmethod(
    lambda img, dsize, interpolation: calls.append(interpolation) or real_resize(
        img, dsize, interpolation=interpolation)),
    "INTER_AREA": cv2.INTER_AREA, "INTER_LINEAR": cv2.INTER_LINEAR,
    "dnn": cv2.dnn})
lb.letterbox(frame, 640)
check("linear by default", calls[-1] == cv2.INTER_LINEAR)
settings.letterbox_interpolation = "area"
lb.letterbox(frame, 640)
check("area when asked, for a frame being shrunk", calls[-1] == cv2.INTER_AREA)
lb.letterbox(np.zeros((300, 200, 3), np.uint8), 640)
check("enlarging a small crop stays linear", calls[-1] == cv2.INTER_LINEAR)
settings.letterbox_interpolation = "linear"
lb.cv2 = cv2


class FakeEngine:
    """A TensorRT engine of a given input shape returning given rows."""
    rows = np.zeros((1, 300, 6), np.float32)

    def __init__(self, path, max_batch=1):
        self.input_shape = FakeEngine.shape
        self.max_batch = 1

    def infer(self, blob):
        self.blob_shape = blob.shape
        FakeEngine.last_blob = blob.shape
        return [FakeEngine.rows]


yolo_detector.TensorRTEngine = FakeEngine
NOW = clock.now()

print("\n3. the detector takes its input from the engine")
FakeEngine.shape = (1, 3, 384, 640)
det = yolo_detector.YOLODetector()
det.detect(frame, "LOUNGE", 1, NOW)
check("a rectangular engine gets a 640x384 blob", FakeEngine.last_blob == (1, 3, 384, 640),
      str(FakeEngine.last_blob))
FakeEngine.shape = (1, 3, 640, 640)
det = yolo_detector.YOLODetector()
det.detect(frame, "LOUNGE", 1, NOW)
check("a square engine, as today", FakeEngine.last_blob == (1, 3, 640, 640))

print("\n4. the pose engine as the detector")
rows = np.zeros((1, 300, 57), np.float32)
# one person at the frame centre in model space: x 300..340, y 280..360
rows[0, 0, :6] = [300, 280, 340, 360, 0.9, 0]
rows[0, 0, 6:] = 1.0                                # its keypoints, ignored here
rows[0, 1, :6] = [10, 10, 20, 20, 0.2, 0]           # below the threshold
FakeEngine.rows = rows
det = yolo_detector.YOLODetector()
res = det.detect(frame, "LOUNGE", 1, NOW)
check("57-column pose rows are read as boxes", len(res.detections) == 1,
      str(len(res.detections)))
b = res.detections[0].bbox if res.detections else None
check("the box is in frame coordinates",
      b is not None and abs(b.x1 - 1200) < 1 and abs(b.y1 - 560) < 1
      and abs(b.x2 - 1360) < 1 and abs(b.y2 - 880) < 1,
      str(b and (b.x1, b.y1, b.x2, b.y2)))
FakeEngine.rows = np.zeros((1, 300, 6), np.float32)
FakeEngine.rows[0, 0] = [300, 280, 340, 360, 0.9, 0]
det = yolo_detector.YOLODetector()
check("the detector's own 6-column rows, as today",
      len(det.detect(frame, "LOUNGE", 1, NOW).detections) == 1)

print("\n5. the replay plays a recording at the rate it really has")
import json as _json                                          # noqa: E402
import subprocess as _sp                                      # noqa: E402
from types import SimpleNamespace as _NS                      # noqa: E402
from tools import replay                                      # noqa: E402

answers = {"night.ts": {"streams": [{"nb_read_packets": "1200"}], "format": {"duration": "60.2"}},
           "day.ts": {"streams": [{"nb_read_packets": "1500"}], "format": {"duration": "60.0"}}}
real_run = replay.subprocess.run
replay.subprocess.run = lambda cmd, **kw: _NS(stdout=_json.dumps(answers[Path(cmd[-1]).name]))
fps, secs = replay._real_rate(Path("night.ts"), 25.0, 1500)
check("an infrared minute (1200 frames in 60 s, declared 25) plays at its 20 a second",
      abs(fps - 19.93) < 0.05 and abs(secs - 60.2) < 1e-6, f"{fps:.2f} fps, {secs} s")
check("a day minute keeps its declared 25", replay._real_rate(Path("day.ts"), 25.0, 1500)[0] == 25.0)


def _no_ffprobe(cmd, **kw):
    raise FileNotFoundError("ffprobe")


replay.subprocess.run = _no_ffprobe
check("no ffprobe: the declared rate stands", replay._real_rate(Path("x.ts"), 25.0, 1500) == (25.0, 60.0))
replay.subprocess.run = real_run

print()
if FAILURES:
    print(f"{len(FAILURES)} check(s) FAILED:")
    for f in FAILURES:
        print(f"  - {f}")
    sys.exit(1)
print("All model-input checks passed.")
