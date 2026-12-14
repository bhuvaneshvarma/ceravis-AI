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
  6. A quick fall keeps the person's id (owner, 2026-12-14): a standing box
     that becomes a lying one where the person stood is the same person —
     sideways, toward the camera or away from it — but never when the lying
     box could be one of two people, nor a box far from where they stood.
  7. A box under the person bar (start_floor) only continues someone already
     tracked: it never starts a track, held in place or not.
  8. A person lost while DOWN (box well under their standing height) is
     waited for tracker_down_lost_secs at that spot (11-29 F2: no box at all
     for 3.5 s on the floor) — a person lost standing still only
     tracker_lost_secs. A track held by an unsure box counts as a person only
     while skeletons keep being found in it.

Run:  PYTHONPATH=edge python tests/test_tracker_expiry.py
"""
import sys
from datetime import timedelta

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

print("\n6. a quick fall keeps the person's id")
STAND = [300.0, 400.0, 120.0, 360.0]                 # cx, cy, w, h: feet at y=580
FALLS = {
    "sideways": [420.0, 540.0, 340.0, 90.0],        # lying to the right, feet where they stood
    "toward the camera": [300.0, 640.0, 160.0, 150.0],
    "away from the camera": [300.0, 500.0, 140.0, 150.0],
}


def fall_ids(landing, others=(), scores=None, reach=True):
    bt = BoTSORT(track_high_thresh=0.5, track_low_thresh=0.1, new_track_thresh=0.6,
                 match_thresh=0.8, lost_secs=2.0, down_reach=reach)
    for _ in range(10):
        NOW[0] += 0.1
        bt.update(np.array([STAND] + list(others), np.float32),
                  np.array([0.9] * (1 + len(others)), np.float32))
    stood = {t.track_id for t in bt.tracked_stracks}
    seen_after = set()
    boxes = [landing] + [o for o in others]
    for _ in range(6):
        NOW[0] += 0.1
        out = bt.update(np.array(boxes, np.float32),
                        np.array(scores or [0.9] * len(boxes), np.float32), start_floor=0.45)
        seen_after |= {t.track_id for t in out}
    return stood, seen_after, bt


for way, landing in FALLS.items():
    stood, after, _ = fall_ids(landing)
    check(f"a fall {way}: the same id lies on the floor", after <= stood and len(after) == 1,
          f"{stood} -> {after}")
stood, after, _ = fall_ids(FALLS["sideways"], reach=False)
check("without stage 3 the same fall was a new person (the bug)", not after & stood,
      f"{stood} -> {after}")
stood, after, _ = fall_ids(FALLS["sideways"], scores=[0.3])
check("a lying box the detector is unsure of (0.3) still continues the person",
      after <= stood and len(after) == 1, f"{stood} -> {after}")
stood, after, bt = fall_ids([900.0, 560.0, 300.0, 90.0])
check("a lying box far from where they stood is not them",
      not (after & stood) or len(after) > 1, f"{stood} -> {after}")
NEXT = [440.0, 400.0, 120.0, 360.0]                  # a second person standing beside
bt = BoTSORT(track_high_thresh=0.5, track_low_thresh=0.1, new_track_thresh=0.6,
             match_thresh=0.8, lost_secs=2.0)
for _ in range(10):
    NOW[0] += 0.1
    bt.update(np.array([STAND, NEXT], np.float32), np.array([0.9, 0.9], np.float32))
stood = {t.track_id for t in bt.tracked_stracks}
after = set()
for _ in range(6):                                   # both missed; one body on the floor between
    NOW[0] += 0.1
    after |= {t.track_id for t in bt.update(np.array([[370.0, 540.0, 300.0, 90.0]], np.float32),
                                            np.array([0.9], np.float32), start_floor=0.45)}
check("a body on the floor within reach of two people is given to neither",
      len(stood) == 2 and not (after & stood), f"{stood} -> {after}")


print("\n7. a box under the person bar continues a person, never starts one")
bt = tracker()
ids = set()
for _ in range(40):                                 # 4 s of a chair at 0.3, held in place
    NOW[0] += 0.1
    ids |= {t.track_id for t in bt.update(BOX, np.array([0.3], np.float32), start_floor=0.45)}
check("an unsure box held still for 4 s never becomes a person", not ids, f"{ids}")
bt = tracker()
for _ in range(10):
    NOW[0] += 0.1
    first = {t.track_id for t in bt.update(BOX, SCORE, start_floor=0.45)}
kept = set()
for _ in range(10):
    NOW[0] += 0.1
    kept |= {t.track_id for t in bt.update(BOX, np.array([0.25], np.float32), start_floor=0.45)}
check("the same person scoring 0.25 for a second keeps their id", kept == first,
      f"{first} -> {kept}")

print("\n8. lost while down: waited for longer at that spot")


def lost_then_back(boxes_before, gap, back):
    bt = BoTSORT(track_high_thresh=0.5, track_low_thresh=0.1, new_track_thresh=0.6,
                 match_thresh=0.8, lost_secs=2.0, down_lost_secs=6.0)
    for b in boxes_before:
        NOW[0] += 0.1
        bt.update(np.array([b], np.float32), np.array([0.9], np.float32))
    before = {t.track_id for t in bt.tracked_stracks}
    empty(bt, gap)
    ids = set()
    for _ in range(5):
        NOW[0] += 0.1
        ids |= {t.track_id for t in bt.update(np.array([back], np.float32),
                                              np.array([0.4], np.float32), start_floor=0.45)}
    return before, ids


DOWN = [300.0, 540.0, 260.0, 90.0]                    # on the floor where they stood
fell = [STAND] * 20 + [[300.0, 470.0, 160.0, 220.0], DOWN, DOWN]
before, ids = lost_then_back(fell, 3.5, DOWN)
check("on the floor, unseen 3.5 s, found again unsure: the same person", ids == before,
      f"{before} -> {ids}")
before, ids = lost_then_back(fell, 7.0, DOWN)
check("unseen longer than tracker_down_lost_secs: not held for ever", not (ids & before),
      f"{before} -> {ids}")
before, ids = lost_then_back([STAND] * 20, 3.5, STAND)
check("lost STANDING for 3.5 s: tracker_lost_secs as before (a new person may come)",
      not (ids & before), f"{before} -> {ids}")

held = Track(track_id=3, camera_id="c", frame_id=1, timestamp=now, bbox=box, confidence=0.3,
             unsure=True)
tracks.update(TrackResult(camera_id="c", frame_id=2, timestamp=now, tracks=[held]))
no_sk = [s.track.track_id for s in ctx.people(now)]
posture.update("c", 3, PoseEstimation(track_id=3, camera_id="c", frame_id=2,
                                      timestamp=now, keypoints=kps))
with_sk = [s.track.track_id for s in ctx.people(now)]
later = now + timedelta(seconds=ctx.UNSURE_SKELETON_SECS + 1)
held2 = held.model_copy(update={"timestamp": later})
tracks.update(TrackResult(camera_id="c", frame_id=3, timestamp=later, tracks=[held2]))
stale = [s.track.track_id for s in ctx.people(later)]
check("an unsure track: a person while skeletons are found in it, not once they stop",
      no_sk == [] and with_sk == [3] and stale == [], f"{no_sk} / {with_sk} / {stale}")

if failures:
    print(f"\n{len(failures)} FAILED: " + "; ".join(failures))
    sys.exit(1)
print("\nAll tracker-expiry checks passed.")
