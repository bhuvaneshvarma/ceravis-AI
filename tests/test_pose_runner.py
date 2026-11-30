"""
PoseRunner: everyone is posed on their own crop, and whose skeleton is read.

  1. Every person in view is posed on their OWN padded crop (the model sees
     the camera's real pixels of them), and gets the skeleton that fits their
     box, in frame coordinates. A small frame (1280x720) is posed whole, once.
  2. A neighbour inside the crop never lends their skeleton: the crop's
     skeletons and the people reaching into it are paired one to one; with no
     skeleton of theirs, nothing is read (the posture holds).
  3. Rate: each person at most pose_person_fps; several people share the
     camera's pose_fps, the one waiting longest first.
  4. Each person's latest skeleton is filed in the pose buffer under their
     track; someone who left is dropped.
  5. An empty room costs nothing: no tracks, no pose inference.

Run:  PYTHONPATH=edge python tests/test_pose_runner.py
"""
import sys

import numpy as np

from common import clock
from config.settings import settings
from detection.detection_schema import BoundingBox
from ingestion.frame_buffer import FrameBuffer
from pose import pose_runner
from pose.pose_buffer import PoseBuffer
from pose.pose_runner import PoseRunner
from pose.pose_schema import Keypoint, PoseEstimation, PoseResult
from pose.posture_buffer import PostureBuffer
from tracking.track_buffer import TrackBuffer
from tracking.track_schema import Track, TrackResult

failures: list[str] = []
REAL_CROP = pose_runner.crop_person
REAL_TIME = pose_runner.time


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


class Clock:
    """The runner's monotonic clock, moved by hand."""
    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        return self.now

    def perf_counter(self):
        return self.now


class Scene:
    """A fake pose model over a scene of skeletons in FRAME coordinates: given a
    crop, it returns the skeletons whose keypoints lie inside it, in CROP
    coordinates — what the real model sees. The crop's frame offset is read
    from the runner's crop_person call."""
    def __init__(self):
        self.skeletons: list[PoseEstimation] = []
        self.crops: list[tuple] = []           # (x1, y1, x2, y2) in frame coordinates
        self.calls = 0
        self._pending = None
        pose_runner.crop_person = self._crop

    def _crop(self, frame, x1, y1, x2, y2, pad):
        crop, ox, oy = REAL_CROP(frame, x1, y1, x2, y2, pad)
        self._pending = (ox, oy, ox + crop.shape[1], oy + crop.shape[0])
        self.crops.append(self._pending)
        return crop, ox, oy

    def estimate(self, frame, camera_id, frame_id, timestamp):
        self.calls += 1
        region, self._pending = self._pending, None
        ox, oy, x2, y2 = region or (0, 0, frame.shape[1], frame.shape[0])
        inside = [s for s in self.skeletons
                  if all(ox <= k.x <= x2 and oy <= k.y <= y2 for k in s.keypoints)]
        return PoseResult(camera_id=camera_id, frame_id=frame_id, timestamp=timestamp,
                          poses=[s.model_copy(update={"keypoints": [
                              Keypoint(x=k.x - ox, y=k.y - oy, confidence=k.confidence)
                              for k in s.keypoints]}) for s in inside])


def world(boxes: dict, size=(1080, 1920)):
    fb, tb, pb = FrameBuffer(), TrackBuffer(), PoseBuffer()
    runner = PoseRunner(fb, pb, tb, PostureBuffer())
    runner._estimator = scene = Scene()
    clk = Clock()
    pose_runner.time = clk
    read = []
    runner._classify = lambda cam, tid, pose, **frame: read.append((tid, pose))

    def place(new: dict):
        tracks = [Track(track_id=t, camera_id="c", frame_id=1, timestamp=clock.now(),
                        bbox=BoundingBox(x1=b[0], y1=b[1], x2=b[2], y2=b[3]), confidence=0.9)
                  for t, b in new.items()]
        tb.update(TrackResult(camera_id="c", frame_id=1, timestamp=clock.now(), tracks=tracks))
    place(boxes)
    frame = np.zeros((*size, 3), np.uint8)
    state = {"fid": 0}

    def tick(dt=0.0):
        clk.now += dt
        state["fid"] += 1
        fb.update(camera_id="c", frame=frame, frame_id=state["fid"],
                  timestamp=clock.now(), fps=10.0)
        runner._tick()
    return runner, scene, read, tick, pb, place


def fits(pose, box) -> bool:
    xs = [k.x for k in pose.keypoints]
    ys = [k.y for k in pose.keypoints]
    return (abs(min(xs) - box[0]) < 1 and abs(max(xs) - box[2]) < 1
            and abs(min(ys) - box[1]) < 1 and abs(max(ys) - box[3]) < 1)


A, B, C = (100, 100, 260, 600), (500, 100, 660, 600), (1200, 100, 1360, 600)

print("\n1. everyone is posed on their own padded crop")
runner, scene, read, tick, pb, place = world({1: A, 2: B, 3: C})
scene.skeletons = [skeleton(*C), skeleton(*A), skeleton(*B)]
tick()
check("one pose inference per person", len(scene.crops) == 3, str(len(scene.crops)))
pad = settings.pose_crop_padding_frac
padded = all(cx1 <= b[0] - pad * (b[2] - b[0]) + 1 and cy1 <= max(0, b[1] - pad * (b[3] - b[1])) + 1
             and cx2 >= b[2] + pad * (b[2] - b[0]) - 1
             for (cx1, cy1, cx2, cy2), b in zip(sorted(scene.crops), (A, B, C)))
check("each crop is the person's box, padded", padded, str(scene.crops))
got = {t: p for t, p in read}
check("all three get a skeleton", sorted(got) == [1, 2, 3], str(sorted(got)))
check("...each their own, back in frame coordinates",
      all(fits(got[t], b) for t, b in ((1, A), (2, B), (3, C))))

print("\n1b. a small frame (1280x720) is posed whole, once")
runner, scene, read, tick, pb, place = world({1: (100, 100, 200, 400), 2: (500, 100, 600, 400)},
                                             size=(720, 1280))
scene.skeletons = [skeleton(500, 100, 600, 400), skeleton(100, 100, 200, 400)]
tick()
got = {t: p for t, p in read}
check("one inference for the whole frame, no crop", scene.calls == 1 and scene.crops == [],
      f"{scene.calls} calls, {len(scene.crops)} crops")
check("...and each person gets the skeleton that fits them",
      sorted(got) == [1, 2] and fits(got[1], (100, 100, 200, 400))
      and fits(got[2], (500, 100, 600, 400)), str(sorted(got)))
check("...filed under their tracks", {p.track_id for p in pb.get("c").poses} == {1, 2})

print("\n2. a neighbour inside the crop never lends their skeleton")
CARER = (150, 80, 320, 560)                 # bending over person 1
runner, scene, read, tick, pb, place = world({1: A, 2: CARER})
scene.skeletons = [skeleton(*CARER), skeleton(*A)]
tick()
got = {t: p for t, p in read}
check("each of the two keeps their own skeleton",
      sorted(got) == [1, 2] and fits(got[1], A) and fits(got[2], CARER), str(sorted(got)))
runner, scene, read, tick, pb, place = world({1: A, 2: CARER})
scene.skeletons = [skeleton(*CARER)]        # person 1's skeleton not found this time
tick()
check("no skeleton of theirs -> nothing read for them (the posture holds)",
      [t for t, _ in read] == [2], str([t for t, _ in read]))

print("\n3. rate: pose_person_fps each, pose_fps shared by the camera")
runner, scene, read, tick, pb, place = world({1: A})
scene.skeletons = [skeleton(*A)]
for _ in range(24):                          # 2 s of frames at 12 frames/s
    tick(1 / 12)
n = len(scene.crops)
want = 2 * settings.pose_person_fps
check(f"alone: about pose_person_fps a second ({n} in 2 s)", abs(n - want) <= 1, str(n))
people = {i: (100 + 150 * i, 100, 220 + 150 * i, 600) for i in range(1, 7)}
runner, scene, read, tick, pb, place = world(people)
scene.skeletons = [skeleton(*b) for b in people.values()]
for _ in range(24):
    tick(1 / 12)
per = {t: sum(1 for x, _ in read if x == t) for t in people}
total = sum(per.values())
check(f"six people share pose_fps ({total} in 2 s)",
      total <= 2 * settings.pose_fps + len(people), str(per))
check("...and each gets their turn", min(per.values()) >= 2 * settings.pose_fps / 6 - 1, str(per))

print("\n4. each person's latest skeleton is filed under their track")
runner, scene, read, tick, pb, place = world({1: A, 2: B})
scene.skeletons = [skeleton(*B), skeleton(*A), skeleton(1500, 100, 1660, 600)]
tick()
filed = {p.track_id for p in pb.get("c").poses}
check("the buffer holds the two people's skeletons, by track", filed == {1, 2}, str(filed))
place({2: B})                                # person 1 left the view
tick(1.0)
filed = {p.track_id for p in pb.get("c").poses}
check("someone who left is dropped from it", filed == {2}, str(filed))

print("\n5. an empty room costs nothing")
runner, scene, read, tick, pb, place = world({})
scene.skeletons = [skeleton(*A)]
tick()
check("no tracks -> no pose inference", scene.crops == [] and read == [])

print("\n6. the detector stopped (AI switched off): its last boxes are not posed")
from datetime import timedelta                                  # noqa: E402
runner, scene, read, tick, pb, place = world({})
scene.skeletons = [skeleton(*A)]
old = clock.now() - timedelta(seconds=30)
runner._tracks.update(TrackResult(camera_id="c", frame_id=1, timestamp=old, tracks=[
    Track(track_id=1, camera_id="c", frame_id=1, timestamp=old,
          bbox=BoundingBox(x1=A[0], y1=A[1], x2=A[2], y2=A[3]), confidence=0.9)]))
tick()
check("boxes 30 s old -> nobody is posed in them (bench, 10:22:41 false fall)",
      scene.crops == [] and read == [])
place({1: A})
tick(0.2)
check("a fresh box is posed again", len(read) == 1)

pose_runner.time = REAL_TIME
pose_runner.crop_person = REAL_CROP
if failures:
    print(f"\n{len(failures)} FAILED: " + "; ".join(failures))
    sys.exit(1)
print("\nAll pose-runner checks passed.")
