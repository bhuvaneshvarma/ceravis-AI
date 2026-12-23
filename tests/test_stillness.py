import time
from itertools import count

import cv2
import numpy as np

from config.settings import settings

settings.stillness_window_secs = 0.8
settings.stillness_burst_interval_secs = 0.1
settings.stillness_burst_count = 3
settings.pixel_noise_min_samples = 5
settings.pixel_noise_window = 40

from detection.detection_schema import BoundingBox            # noqa: E402
from ingestion.frame_buffer import FrameBuffer                 # noqa: E402
from pose.pose_buffer import PoseBuffer                       # noqa: E402
from pose.pose_schema import Keypoint, PoseEstimation, PoseResult  # noqa: E402
from pose.posture_buffer import PostureBuffer, PostureRecord  # noqa: E402
from pose.posture_classifier import Posture, PostureTracker   # noqa: E402
from rules.rule_context import RuleContext                    # noqa: E402
from rules.stillness_rule import StillnessRule                # noqa: E402
from tracking.track_buffer import TrackBuffer                 # noqa: E402
from tracking.track_schema import Track, TrackResult          # noqa: E402
from common import clock                       # noqa: E402


_FID = count(1)

BASE = {0: (200, 100), 5: (190, 150), 6: (210, 150), 7: (185, 220), 8: (215, 220),
        9: (180, 260), 10: (220, 260), 11: (195, 300), 12: (205, 300),
        13: (190, 380), 14: (210, 380), 15: (190, 460), 16: (210, 460)}


_CONF = {0: .92, 5: .90, 6: .90, 7: .72, 8: .71, 9: .44, 10: .42,
         11: .88, 12: .87, 13: .55, 14: .54, 15: .28, 16: .27}
_RNG = np.random.default_rng(4)
_FRAME_W, _FRAME_H = 640, 520


def _kp17(coords: dict, jitter: bool = True) -> list[Keypoint]:
    out = []
    for i in range(17):
        if i not in coords:
            out.append(Keypoint(x=0.0, y=0.0, confidence=0.0))
            continue
        x, y = coords[i]
        c = _CONF[i]
        if jitter:
            sd = 2 + 26 * (1 - c)
            x += _RNG.normal(0, sd)
            y += _RNG.normal(0, sd)
        out.append(Keypoint(x=float(x), y=float(y), confidence=c))
    return out


def _render(*bodies: dict) -> np.ndarray:
    img = np.full((_FRAME_H, _FRAME_W), 40, np.float32)
    for coords in bodies:
        if 5 in coords and 11 in coords:
            cx = int((coords[5][0] + coords[6][0]) / 2)
            cy = int((coords[5][1] + coords[11][1]) / 2)
            cv2.ellipse(img, (cx, cy), (46, 82), 0, 0, 360, 150, -1)
        if 0 in coords:
            cv2.circle(img, (int(coords[0][0]), int(coords[0][1])), 28, 175, -1)
        for i in (9, 10, 13, 14, 15, 16):
            if i in coords:
                cv2.circle(img, (int(coords[i][0]), int(coords[i][1])), 13, 200, -1)
    img += _RNG.normal(0, 3.0, img.shape)
    return np.clip(img, 0, 255).astype(np.uint8)


def _world(with_frames: bool = True):
    tracks = TrackBuffer()
    poses, postures = PoseBuffer(), PostureBuffer()
    frames = FrameBuffer() if with_frames else None
    ctx = RuleContext(frames=frames, detections=None, tracks=tracks, poses=poses,
                      postures=postures, posture_tracker=PostureTracker())
    return ctx, tracks, poses, postures, frames


def _shift(coords: dict, dx: int) -> dict:
    return {i: (x + dx, y) for i, (x, y) in coords.items()}


def _tick(bufs, cam: str, tid: int, coords: dict,
          posture: Posture = Posture.SITTING) -> None:
    _tick_people(bufs, cam, [(tid, coords, posture)])


def _tick_people(bufs, cam: str, people: list) -> None:
    _, tracks, poses, postures, frames = bufs
    now = clock.now()
    fid = next(_FID)
    placed = [(tid, _shift(c, 320 * i), pos) for i, (tid, c, pos) in enumerate(people)]
    if frames is not None:
        frames.update(cam, _render(*(c for _, c, _ in placed)), fid, now, 15.0)
    tracks.update(TrackResult(
        camera_id=cam, frame_id=fid, timestamp=now,
        tracks=[Track(track_id=tid, camera_id=cam, frame_id=fid, timestamp=now,
                      bbox=BoundingBox(x1=150 + 320 * i, y1=80, x2=260 + 320 * i, y2=480),
                      confidence=0.9) for i, (tid, _, _) in enumerate(placed)]))
    for tid, _, pos in placed:
        postures.update(PostureRecord(camera_id=cam, track_id=tid, posture=pos,
                                      confidence=0.9, timestamp=now,
                                      torso_angle_deg=30.0, knee_angle_deg=120.0))
    poses.update(PoseResult(camera_id=cam, frame_id=fid, timestamp=now,
                            poses=[PoseEstimation(track_id=tid, camera_id=cam,
                                                  frame_id=fid, timestamp=now,
                                                  keypoints=_kp17(c))
                                   for tid, c, _ in placed]))


def _run(rule, bufs, secs: float, frame, dt: float = 0.05) -> list:
    events = []
    for k in range(int(secs / dt)):
        coords, posture = frame(k)
        _tick(bufs, "camA", 1, coords, posture)
        events += rule.evaluate(bufs[0])
        time.sleep(dt)
    return events


def _wiggled(k: int) -> dict:
    c = dict(BASE)
    c[9] = (180 + (40 if k % 2 else 0), 260)
    return c


def test_frozen_fires_no_motion():
    rule = StillnessRule()
    bufs = _world()
    events = _run(rule, bufs, 1.5, lambda k: (BASE, Posture.SITTING))
    kinds = [e.event_type for e in events]
    print(f"[frozen] events={kinds}")
    assert "no_motion" in kinds, "a frozen skeleton must raise the CRITICAL no_motion"
    nm = [k for k in kinds if k.startswith("no_motion")]
    assert nm[0] == "no_motion", "the no_motion slot must OPEN with the alert"
    tail = kinds[kinds.index("no_motion"):]
    assert "no_transition_snapshot" not in tail, \
        "once no_motion is active it must suppress the routine no_transition"
    held = [e.duration_secs for e in events if e.event_type.startswith("no_motion")]
    assert all(h is not None and h >= settings.stillness_window_secs for h in held), held
    assert held == sorted(held), f"the held time must only grow: {held}"
    print("[frozen] PASS")


def test_stitching_fires_no_transition_only():
    rule = StillnessRule()
    bufs = _world()
    events = _run(rule, bufs, 1.5, lambda k: (_wiggled(k), Posture.SITTING))
    kinds = [e.event_type for e in events]
    print(f"[stitching] events={kinds}")
    assert "no_motion" not in kinds and "no_motion_snapshot" not in kinds, \
        "a moving hand must keep no_motion from ever firing"
    assert "no_transition_snapshot" in kinds, \
        "an hour of unchanged posture while active must raise no_transition"
    nt = [e for e in events if e.event_type == "no_transition_snapshot"]
    assert all(e.detail == "sitting" for e in nt), "no_transition names the posture held"
    assert all(e.duration_secs >= settings.stillness_window_secs for e in nt)
    print("[stitching] PASS")


def test_posture_changes_fire_nothing():
    rule = StillnessRule()
    bufs = _world()
    flip = lambda k: (_wiggled(k),
                      Posture.SITTING if (k // 6) % 2 else Posture.STANDING)
    events = _run(rule, bufs, 1.5, flip)
    print(f"[posture flip] events={[e.event_type for e in events]}")
    assert not events, "moving AND changing posture must stay silent"
    print("[posture flip] PASS")


def test_stale_camera_never_false_alarms():
    rule = StillnessRule()
    rule.FRESH_SECS = 0.3
    bufs = _world()
    ctx = bufs[0]
    events = []
    for k in range(8):
        _tick(bufs, "camA", 1, BASE)
        events += rule.evaluate(ctx)
        time.sleep(0.05)
    for k in range(24):
        _tick(bufs, "camB", 7, _wiggled(k))
        events += rule.evaluate(ctx)
        time.sleep(0.05)
    kinds = [e.event_type for e in events]
    print(f"[stale camera] events={kinds}")
    assert "no_motion" not in kinds and "no_motion_snapshot" not in kinds, \
        "a stale camera snapshot must never raise no_motion for an active person"
    print("[stale camera] PASS")


def test_pose_jitter_alone_never_blocks_no_motion():
    rule = StillnessRule()
    bufs = _world()
    events = _run(rule, bufs, 1.5, lambda k: (BASE, Posture.SITTING))
    kinds = [e.event_type for e in events]
    assert "no_motion" in kinds, (
        "keypoint jitter on a motionless person must NOT reset the clock — "
        "this is the max-over-keypoints regression")
    tail = kinds[kinds.index("no_motion"):]
    assert "no_transition_snapshot" not in tail
    print(f"[jitter guard] no_motion survived realistic jitter  PASS")


def test_no_pixel_channel_holds_instead_of_false_alarming():
    rule = StillnessRule()
    bufs = _world(with_frames=False)
    events = _run(rule, bufs, 1.5, lambda k: (BASE, Posture.SITTING))
    kinds = [e.event_type for e in events]
    assert "no_motion" not in kinds and "no_motion_snapshot" not in kinds,         "no_motion must never fire on the pose channel alone"
    v = rule.status()[0]["verdict"]
    assert v is not None and not v.pixel_ready, "expected the pixel channel down"
    print(f"[no pixels] held, reason={v.reason!r}  PASS")


def test_two_people_each_on_their_own_clock():
    rule = StillnessRule()
    bufs = _world()
    events = []
    for k in range(int(1.5 / 0.05)):
        _tick_people(bufs, "camA", [(1, BASE, Posture.SITTING),
                                    (2, _wiggled(k), Posture.SITTING)])
        events += rule.evaluate(bufs[0])
        time.sleep(0.05)
    by = [(e.event_type, e.track_id) for e in events]
    print(f"[two people] events={by}")
    assert ("no_motion", 1) in by, "the frozen person must raise no_motion"
    assert all(tid == 1 for et, tid in by if et.startswith("no_motion")), (
        "the moving person must never raise no_motion")
    assert not any(et == "no_transition_snapshot" for et, _ in by), (
        "with two people seen, no_transition is not narrated")
    people = {(r["camera_id"], r["track_id"]) for r in rule.status()}
    assert people == {("camA", 1), ("camA", 2)}, people
    print("[two people] PASS")


if __name__ == "__main__":
    test_frozen_fires_no_motion()
    test_stitching_fires_no_transition_only()
    test_posture_changes_fire_nothing()
    test_stale_camera_never_false_alarms()
    test_pose_jitter_alone_never_blocks_no_motion()
    test_no_pixel_channel_holds_instead_of_false_alarming()
    test_two_people_each_on_their_own_clock()
    print("ALL STILLNESS TESTS PASSED")
