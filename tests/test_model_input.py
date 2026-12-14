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
rows[0, 1, :6] = [10, 10, 20, 20, 0.05, 0]          # below the detector's floor (tracker_low_thresh)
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

print("\n5. the replay plays a recording at the rate it really has, each frame at its own time")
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
check("no ffprobe: no frame times (the file's rate is used)", replay._frame_times(Path("x.mp4")) is None)

# A file joined from recordings: 2 s of infrared at 20 a second, then 2 s of day at
# 25 — listed by ffprobe in packet order (not always the order shown), from 100 s.
joined = [100 + i / 20 for i in range(40)] + [102 + i / 25 for i in range(50)]
listed = joined[:]
listed[3], listed[4] = listed[4], listed[3]
replay.subprocess.run = lambda cmd, **kw: _NS(stdout="\n".join(f"{v:.6f}," for v in listed) + "\n")
times = replay._frame_times(Path("joined.mp4"))
check("each frame's own time, from 0, in the order shown",
      times is not None and len(times) == 90 and times[0] == 0 and times == sorted(times)
      and abs(times[40] - 2.0) < 1e-6, str(times and times[:5]))
due = replay._frame_due
check("1 s in: frame 20 (the infrared part at 20 a second, not 23.5)", due(times, 22.5, 1.0) == 20)
check("3 s in: frame 65 (2 s at 20, then 1 s at 25)", due(times, 22.5, 3.0) == 65)
check("past the last listed frame: on at the file's rate", due(times, 25.0, 4.5) == 89 + 13)
check("no times: the rate as before", due(None, 25.0, 2.0) == 50)
replay.subprocess.run = real_run

print("\n6. the replay's proof video: real speed, the person's own labels")
import tempfile                                               # noqa: E402

tmp = Path(tempfile.mkdtemp())
(tmp / "labels.json").write_text(_json.dumps({"2026-11-29": {"gt": [
    {"camera": "LIVING_ROOM", "start": "18:53:22", "end": "18:53:26", "kind": "fall",
     "note": "fall in front of the camera", "id": "F8"}]}}), encoding="utf-8")
labels = replay._load_labels(f"{tmp / 'labels.json'}:2026-11-29")
check("a label file reads as (camera, start, end, caption)",
      len(labels) == 1 and labels[0][0] == "LIVING_ROOM" and labels[0][1].strftime("%H:%M:%S") == "18:53:22"
      and "FALL" in labels[0][3], str(labels))
written = []


class _Writer:
    def __init__(self, *a):
        pass

    def write(self, img):
        written.append(img.shape)

    def release(self):
        pass


real_writer, real_time = replay.cv2.VideoWriter, replay.time
MONO = [100.0]
replay.cv2.VideoWriter = _Writer
replay.time = _NS(monotonic=lambda: MONO[0])
ann = replay.Annotator(tmp, labels, None)
cam = _NS(camera_id="LIVING_ROOM", position=12.0, path=Path("x.ts"))
ann._emit(cam, np.zeros((720, 1280, 3), np.uint8), "1 person")
MONO[0] += 0.35                                               # the loop fell behind
ann._emit(cam, np.zeros((720, 1280, 3), np.uint8), "1 person")
check("a late frame is repeated to keep real speed (10 a second)", len(written) == 4, str(len(written)))
check("the bars sit outside the picture (720 + 40 + 130 rows)", written[0][:2] == (890, 1280), str(written[0]))
replay.cv2.VideoWriter, replay.time = real_writer, real_time

print()
if FAILURES:
    print(f"{len(FAILURES)} check(s) FAILED:")
    for f in FAILURES:
        print(f"  - {f}")
    sys.exit(1)
print("All model-input checks passed.")
