"""
BoT-SORT lost-track expiry is WALL TIME, and an empty frame is still a step.

  1. Missed for less than tracker_lost_secs (turned, hidden): the same id
     comes back when they are seen again at the same spot.
  2. Gone longer (the room stayed empty): the next person at that spot gets
     a NEW id — the old one is never inherited.
  3. The same holds at any detection rate: a slow (idle) rate does not keep a
     lost track alive longer.
  4. A box under tracker_new_track_thresh that holds its place
     (tracker_persist_frames sightings over at least tracker_lost_secs) starts a
     track: a person first seen already lying scores 0.45-0.6. A short gap does
     not restart it; a box that moves never starts one; a person missed for a
     moment is re-found by their own track; a box inside a tracked person
     (their upper body) is that person.
  5. Such a track counts as a person for the rules only once a skeleton has
     been found in it — a chair or a coat never shows one.

Run:  PYTHONPATH=edge python tests/test_tracker_expiry.py
"""
import sys

import numpy as np

import tracking.botsort as bs
from tracking.botsort import BoTSORT

failures: list[str] = []
NOW = [1000.0]
bs.time.monotonic = lambda: NOW[0]          # a clock the test drives


def check(label: str, ok: bool, detail: str = "") -> None:
    print(f"  {'ok  ' if ok else 'FAIL'}  {label}{('  — ' + detail) if detail else ''}")
    if not ok:
        failures.append(label)


def tracker():
    return BoTSORT(track_high_thresh=0.5, track_low_thresh=0.1, new_track_thresh=0.6,
                   match_thresh=0.8, lost_secs=2.0)


BOX = np.array([[300.0, 400.0, 120.0, 360.0]], np.float32)
SCORE = np.array([0.9], np.float32)
EMPTY = (np.zeros((0, 4), np.float32), np.zeros(0, np.float32))


def seen(bt, dt=0.1):
    NOW[0] += dt
    out = bt.update(BOX, SCORE)
    return out[0].track_id if out else None


def empty(bt, secs, dt=0.1):
    for _ in range(int(round(secs / dt))):
        NOW[0] += dt
        bt.update(*EMPTY)


print("\n1. a short miss keeps the id")
bt = tracker()
for _ in range(5):
    tid = seen(bt)
empty(bt, 1.0)
check("missed 1 s, seen again at the same spot: same id", seen(bt) == tid)

print("\n2. an emptied room does not hand the id to the next person")
bt = tracker()
for _ in range(5):
    tid = seen(bt)
empty(bt, 3.0)
seen(bt)                                     # a new track confirms on its 2nd sighting
new = seen(bt)
check("empty 3 s (> lost_secs), someone at the same spot: a NEW id",
      new is not None and new != tid, f"{tid} -> {new}")

print("\n3. the same at a slow (idle) detection rate")
bt = tracker()
for _ in range(5):
    tid = seen(bt)
empty(bt, 3.0, dt=0.5)                       # 2 fps idle rate: only 6 steps
seen(bt, dt=0.5)
new = seen(bt, dt=0.5)
check("3 s at 2 fps also expires the lost track", new is not None and new != tid,
      f"{tid} -> {new}")

print("\n4. a weak box that stays in place starts a track (a person found lying)")
WEAK = np.array([0.52], np.float32)              # stage-1 box, under new_track_thresh
LOW = np.array([0.46], np.float32)               # stage-2 box


def step(bt, box, score, dt=0.1):
    NOW[0] += dt
    return bt.update(box, score)


def first_track(counts):
    return next((i for i, n in enumerate(counts) if n), None)


for label, score in (("0.52", WEAK), ("0.46", LOW)):
    bt = tracker()
    born = [len(step(bt, BOX, score)) for _ in range(25)]
    out = step(bt, BOX, score)
    at = first_track(born)
    check(f"a {label} box in place: a track once it held 2 s (lost_secs), and it stays",
          at == 20 and all(born[at:]) and len(out) == 1 and out[0].weak_born,
          f"first at frame {at}")

bt = tracker()
moving = [len(step(bt, BOX + np.array([[60.0 * k, 0, 0, 0]], np.float32), WEAK))
          for k in range(10)]
check("a weak box that moves never starts one", moving == [0] * 10, f"{moving}")

bt = tracker()
gappy = [len(step(bt, *(EMPTY if k % 4 == 3 else (BOX, WEAK)))) for k in range(30)]
at = first_track(gappy)
check("a weak box flickering (missing every 4th frame) still starts one, after 2 s",
      at is not None and at >= 20, f"first at frame {at}")

bt = tracker()
for _ in range(10):
    step(bt, BOX, WEAK)                          # 1 s, then gone 3 s
for _ in range(30):
    step(bt, *EMPTY)
back = [len(step(bt, BOX, WEAK)) for _ in range(15)]
check("a weak box gone longer than 2 s starts counting again", max(back) == 0, f"{back}")

bt = tracker()
step(bt, *EMPTY)                                 # past the tracker's first frame
strong = [step(bt, BOX, SCORE) for _ in range(3)]
check("a strong box is unchanged: a track on its 2nd frame, not weak-born",
      [len(s) for s in strong] == [0, 1, 1] and not strong[1][0].weak_born)

bt = tracker()
for _ in range(5):
    step(bt, BOX, SCORE)
ids = {t.track_id for _ in range(10) for t in step(bt, BOX, LOW)}
check("a tracked person whose score sinks keeps one track, no second born",
      len(ids) == 1, f"{ids}")

bt = tracker()
ids = {t.track_id for _ in range(5) for t in step(bt, BOX, SCORE)}
step(bt, *EMPTY)                                 # missed once: their track is LOST
ids |= {t.track_id for _ in range(15) for t in step(bt, BOX, LOW)}   # 1.5 s of weak boxes
ids |= {t.track_id for _ in range(5) for t in step(bt, BOX, SCORE)}
check("a person missed for a moment, then weak, is re-found by their own track",
      len(ids) == 1, f"{ids}")

bt = tracker()
step(bt, *EMPTY)                                 # past the tracker's first frame
PERSON = np.array([[300.0, 400.0, 120.0, 360.0]], np.float32)      # full body
UPPER = np.array([[300.0, 290.0, 100.0, 130.0]], np.float32)       # its upper body
both = np.concatenate([PERSON, UPPER])
counts = [len(step(bt, both, np.array([0.9, 0.52], np.float32))) for _ in range(30)]
check("a weak box inside a tracked person (the upper body) never starts a second track",
      max(counts) == 1, f"{counts}")

bt = tracker()
step(bt, *EMPTY)
CARER = np.array([[300.0, 300.0, 120.0, 360.0]], np.float32)       # standing
LYING = np.array([[420.0, 470.0, 300.0, 90.0]], np.float32)        # on the floor beside
pair = np.concatenate([CARER, LYING])
counts = [len(step(bt, pair, np.array([0.9, 0.5], np.float32))) for _ in range(25)]
check("someone lying on the floor beside a standing carer still gets a track",
      counts[-1] == 2, f"{counts}")

print("\n5. a weak-born track counts as a person once a skeleton is found in it")
from common import clock                                    # noqa: E402
from detection.detection_buffer import DetectionBuffer      # noqa: E402
from ingestion.frame_buffer import FrameBuffer              # noqa: E402
from pose.pose_buffer import PoseBuffer                     # noqa: E402
from pose.pose_schema import Keypoint, PoseEstimation       # noqa: E402
from pose.posture_buffer import PostureBuffer               # noqa: E402
from pose.posture_classifier import PostureTracker          # noqa: E402
from rules.rule_context import RuleContext                  # noqa: E402
from detection.detection_schema import BoundingBox          # noqa: E402
from tracking.track_buffer import TrackBuffer               # noqa: E402
from tracking.track_schema import Track, TrackResult        # noqa: E402

now = clock.now()
tracks, posture = TrackBuffer(), PostureTracker()
box = BoundingBox(x1=240.0, y1=220.0, x2=360.0, y2=580.0)
tracks.update(TrackResult(camera_id="c", frame_id=1, timestamp=now, tracks=[
    Track(track_id=1, camera_id="c", frame_id=1, timestamp=now, bbox=box, confidence=0.9),
    Track(track_id=2, camera_id="c", frame_id=1, timestamp=now, bbox=box, confidence=0.5,
          weak_born=True)]))
ctx = RuleContext(frames=FrameBuffer(), detections=DetectionBuffer(), tracks=tracks,
                  poses=PoseBuffer(), postures=PostureBuffer(), posture_tracker=posture)
before = sorted(s.track.track_id for s in ctx.people(now))
kps = [Keypoint(x=300.0, y=300.0 + 10 * i, confidence=0.9) for i in range(17)]
posture.update("c", 2, PoseEstimation(track_id=2, camera_id="c", frame_id=1,
                                      timestamp=now, keypoints=kps))
after = sorted(s.track.track_id for s in ctx.people(now))
check("not a person before its skeleton, a person after; others unaffected",
      before == [1] and after == [1, 2], f"{before} -> {after}")

if failures:
    print(f"\n{len(failures)} FAILED: " + "; ".join(failures))
    sys.exit(1)
print("\nAll tracker-expiry checks passed.")
