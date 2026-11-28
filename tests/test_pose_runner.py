"""
PoseRunner: whose skeleton is read, and where it is filed — for everyone.

  1. Every person in view gets a pose: the whole frame is posed once and each
     skeleton goes to the person whose box it fits.
  2. One skeleton per person and one person per skeleton, the best fits first.
  3. Each skeleton is filed in the pose buffer under its person's track, so
     every rule reads that person's own body points; a skeleton that fits
     nobody is not filed.
  4. An empty room costs nothing: no tracks, no pose inference.

Run:  PYTHONPATH=edge python tests/test_pose_runner.py
"""
import sys

import numpy as np

from common import clock
from detection.detection_schema import BoundingBox
from ingestion.frame_buffer import FrameBuffer
from pose.pose_buffer import PoseBuffer
from pose.pose_runner import PoseRunner
from pose.pose_schema import Keypoint, PoseEstimation, PoseResult
from pose.posture_buffer import PostureBuffer
from tracking.track_buffer import TrackBuffer
from tracking.track_schema import Track, TrackResult

failures: list[str] = []


def check(label: str, ok: bool, detail: str = "") -> None:
    print(f"  {'ok  ' if ok else 'FAIL'}  {label}{('  — ' + detail) if detail else ''}")
    if not ok:
        failures.append(label)


def skeleton(x1, y1, x2, y2, conf=0.9):
    """17 keypoints spread over a box (frame coordinates)."""
    xs = np.linspace(x1, x2, 17)
    ys = np.linspace(y1, y2, 17)
    return PoseEstimation(track_id=None, camera_id="c", frame_id=0, timestamp=clock.now(),
                          keypoints=[Keypoint(x=float(x), y=float(y), confidence=conf)
                                     for x, y in zip(xs, ys)])


class Estimator:
    """Returns the poses it is given."""
    def __init__(self):
        self.calls = 0
        self.poses = []

    def estimate(self, frame, camera_id, frame_id, timestamp):
        self.calls += 1
        return PoseResult(camera_id=camera_id, frame_id=frame_id,
                          timestamp=timestamp, poses=list(self.poses))


def world(boxes: dict):
    fb, tb, pb = FrameBuffer(), TrackBuffer(), PoseBuffer()
    runner = PoseRunner(fb, pb, tb, PostureBuffer())
    runner._estimator = est = Estimator()
    read = []
    runner._classify = lambda cam, tid, pose, frame_h=0: read.append((tid, pose))
    tracks = [Track(track_id=t, camera_id="c", frame_id=1, timestamp=clock.now(),
                    bbox=BoundingBox(x1=b[0], y1=b[1], x2=b[2], y2=b[3]), confidence=0.9)
              for t, b in boxes.items()]
    tb.update(TrackResult(camera_id="c", frame_id=1, timestamp=clock.now(), tracks=tracks))
    frame = np.zeros((1080, 1920, 3), np.uint8)
    state = {"fid": 0}

    def new_frame():
        state["fid"] += 1
        fb.update(camera_id="c", frame=frame, frame_id=state["fid"],
                  timestamp=clock.now(), fps=10.0)
    return runner, est, read, new_frame, pb


A, B, C = (100, 100, 260, 600), (300, 100, 460, 600), (900, 100, 1060, 600)

print("\n1. everyone in view gets a pose, from ONE pass over the frame")
runner, est, read, new_frame, pb = world({1: A, 2: B, 3: C})
est.poses = [skeleton(*C), skeleton(*A), skeleton(*B)]
new_frame(); runner._tick()
check("one pose inference for the frame", est.calls == 1, str(est.calls))
check("all three people get their skeleton", sorted(t for t, _ in read) == [1, 2, 3],
      str([t for t, _ in read]))
fit = {t: (min(k.x for k in p.keypoints), max(k.x for k in p.keypoints)) for t, p in read}
check("...each the one that fits their own box",
      all(abs(fit[t][0] - b[0]) < 1 and abs(fit[t][1] - b[2]) < 1
          for t, b in ((1, A), (2, B), (3, C))), str(fit))

print("\n2. one skeleton per person, one person per skeleton")
runner, est, read, new_frame, pb = world({1: A, 2: B})
est.poses = [skeleton(*A), skeleton(110, 100, 270, 600), skeleton(*B)]  # two fit A
new_frame(); runner._tick()
check("each person gets exactly one skeleton", sorted(t for t, _ in read) == [1, 2],
      str([t for t, _ in read]))

print("\n3. each skeleton is filed under its person")
runner, est, read, new_frame, pb = world({1: A, 2: B})
est.poses = [skeleton(*B), skeleton(*A), skeleton(1500, 100, 1660, 600)]  # one fits nobody
new_frame(); runner._tick()
filed = {p.track_id for p in pb.get("c").poses}
check("the buffer holds the two people's skeletons, by track", filed == {1, 2}, str(filed))
check("a skeleton that fits nobody is not filed", len(pb.get("c").poses) == 2)

print("\n4. an empty room costs nothing")
runner, est, read, new_frame, pb = world({})
est.poses = [skeleton(*A)]
new_frame(); runner._tick()
check("no tracks -> no pose inference", est.calls == 0 and read == [])

if failures:
    print(f"\n{len(failures)} FAILED: " + "; ".join(failures))
    sys.exit(1)
print("\nAll pose-runner checks passed.")
