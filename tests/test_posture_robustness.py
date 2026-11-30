"""
Posture robustness: the three failure cases, all body-relative (no camera
calibration). Each is tested in BOTH directions so a gate that suppresses
everything is not mistaken for one that works.

  CASE 2  walking OUT of frame — the lower body is clipped by the edge. The
          legs vanishing must NOT be read as a sit; the posture holds.
  CASE 3  sitting behind a TABLE — the legs are hidden but the body is well
          inside the frame. The knee cue is gone, so a clear head drop (with
          the body staying put) is the sit. This was stuck at STANDING forever.
  RECEDE  a person walking AWAY drops their head in the image AND shrinks. That
          is not a sit — the shrink (measured on the posture-invariant shoulder
          width) must veto the head-only call.

Run:  PYTHONPATH=edge python tests/test_posture_robustness.py
"""
import sys
from datetime import timedelta

from common import clock
from config.settings import settings
from pose.pose_schema import Keypoint, PoseEstimation
from pose.posture_classifier import Posture, PostureTracker


FRAME_H = 720
failures: list[str] = []


def check(label: str, ok: bool, detail: str = "") -> None:
    print(f"  {'ok  ' if ok else 'FAIL'}  {label}{('  — ' + detail) if detail else ''}")
    if not ok:
        failures.append(label)


def _kp(coords: dict) -> list:
    out = []
    for i in range(17):
        if i in coords:
            x, y = coords[i]
            out.append(Keypoint(x=float(x), y=float(y), confidence=0.9))
        else:
            out.append(Keypoint(x=0.0, y=0.0, confidence=0.0))
    return out


def body(head_y, sh_y, hip_y, knee_y=None, ank_y=None, cx=200, sh_w=44):
    """A skeleton. Legs are included only when knee_y/ank_y are given (else they
    read as hidden). sh_w is the shoulder width — the recede/approach scale."""
    d = {0: (cx, head_y), 1: (cx - 9, head_y - 2), 2: (cx + 9, head_y - 2),
         3: (cx - 15, head_y), 4: (cx + 15, head_y),
         5: (cx - sh_w // 2, sh_y), 6: (cx + sh_w // 2, sh_y),
         11: (cx - 16, hip_y), 12: (cx + 16, hip_y)}
    if knee_y is not None:
        d[13] = (cx - 20, knee_y); d[14] = (cx + 20, knee_y)
    if ank_y is not None:
        d[15] = (cx - 16, ank_y); d[16] = (cx + 16, ank_y)
    return _kp(d)


def feed(tr, tid, frames, t0, dt=0.1):
    """frames: list of keypoint lists. Returns (last posture, end time)."""
    t = t0
    last = None
    for kps in frames:
        pose = PoseEstimation(track_id=tid, camera_id="c", frame_id=0,
                              timestamp=t, keypoints=kps)
        last = tr.update("c", tid, pose, frame_h=FRAME_H).posture
        t = t + timedelta(seconds=dt)
    return last, t


# A clean, fully-visible standing person (feet well inside a 720-tall frame).
STAND = body(head_y=100, sh_y=165, hip_y=330, knee_y=450, ank_y=560)


print("\n1. legs CUT OFF at the frame edge (walking out) is never a sit")
tr = PostureTracker()
t0 = clock.now()
_, t1 = feed(tr, 1, [STAND] * 5, t0)                 # establish STANDING
# now the person walks out the bottom: knees/ankles gone, the lowest visible
# joint (hips) sits right on the frame's bottom edge, and the head slides DOWN
# the image the way perspective makes it — the classic false-sit trigger.
walkout = [body(head_y=h, sh_y=h + 70, hip_y=700)     # hips at 700 of 720 -> truncated
           for h in (300, 350, 400, 440, 470, 470)]
last, _ = feed(tr, 1, walkout, t1)
check("posture holds (not flipped to sitting) as the legs clip off",
      last in (Posture.STANDING, Posture.WALKING), str(last))


print("\n1b. a LOADED GPU (4.5 pose frames/s per camera) still sees sit and walk")
# The bench on 2026-09-24: pose ran ~4.5 frames/s per camera, so the last 8
# samples spanned ~1.8 s and every 'within 1.5 s' check failed -> a seated
# person stayed STANDING. The window is time now, not a sample count.
SLOW = 1 / 4.5
trs = PostureTracker()
t0 = clock.now()
_, t1 = feed(trs, 11, [STAND] * 8, t0, dt=SLOW)
slow_sit = [body(head_y=h, sh_y=h + 60, hip_y=360, sh_w=44)
            for h in (170, 210, 245, 265, 265, 265, 265, 265)]
last, _ = feed(trs, 11, slow_sit, t1, dt=SLOW)
check("at 4.5 frames/s the head-drop sit (legs hidden) is read as SITTING",
      last == Posture.SITTING, str(last))
trw = PostureTracker()
_, t1 = feed(trw, 12, [STAND] * 8, t0, dt=SLOW)
walk = [body(head_y=100, sh_y=165, hip_y=330, knee_y=450, ank_y=560, cx=200 + 35 * i)
        for i in range(1, 9)]
last, _ = feed(trw, 12, walk, t1, dt=SLOW)
check("at 4.5 frames/s a steady walk is read as WALKING", last == Posture.WALKING, str(last))


print("\n1c. a FAST pose rate (12 frames/s) still sees a slow sit-down and stand-up")
# 2.0 poses up to 12 frames/s: held to 8 samples, the 1.5 s head window was
# 0.6 s, and a sit-down taking 3 s never showed the head drop it needs — the
# label stayed STANDING (bench, 2026-11-29). The windows hold their full time.
FAST = 1 / 12


def seated(f: float) -> list:
    """f = 0 standing (STAND) .. 1 seated on a chair, side-on, legs seen."""
    lerp = lambda a, b: a + (b - a) * f  # noqa: E731
    hip, knee_x = lerp(330, 430), lerp(0, 90)
    return _kp({0: (200, lerp(100, 200)), 1: (191, lerp(98, 198)), 2: (209, lerp(98, 198)),
                3: (185, lerp(100, 200)), 4: (215, lerp(100, 200)),
                5: (178, lerp(165, 265)), 6: (222, lerp(165, 265)),
                11: (184, hip), 12: (216, hip),
                13: (184 + knee_x, lerp(450, 440)), 14: (216 + knee_x, lerp(450, 440)),
                15: (184 + knee_x, 560), 16: (216 + knee_x, 560)})


trf = PostureTracker()
_, t1 = feed(trf, 13, [STAND] * 24, clock.now(), dt=FAST)
down = [seated(i / 36) for i in range(37)] + [seated(1.0)] * 24     # 3 s down, 2 s seated
last, t2 = feed(trf, 13, down, t1, dt=FAST)
check("at 12 frames/s a 3 s sit-down is read as SITTING", last == Posture.SITTING, str(last))
up = [seated(1 - i / 36) for i in range(37)] + [STAND] * 24          # 3 s up, 2 s standing
last, _ = feed(trf, 13, up, t2, dt=FAST)
check("...and a 3 s stand-up as STANDING", last == Posture.STANDING, str(last))


print("\n2. sitting behind a TABLE (legs hidden, body inside frame) IS a sit")
tr2 = PostureTracker()
t0 = clock.now()
_, t1 = feed(tr2, 2, [STAND] * 5, t0)                # establish STANDING
# sit down: head + shoulders drop, hips settle mid-frame (well above the edge),
# legs hidden by the desk. Shoulder width unchanged -> not receding.
tablesit = [body(head_y=h, sh_y=h + 60, hip_y=360, sh_w=44)
            for h in (170, 210, 245, 265, 265, 265, 265)]
last, _ = feed(tr2, 2, tablesit, t1)
check("the head-drop with the legs hidden is read as SITTING",
      last == Posture.SITTING, str(last))


print("\n3. a person walking AWAY (head drops but body SHRINKS) is NOT a sit")
tr3 = PostureTracker()
t0 = clock.now()
_, t1 = feed(tr3, 3, [STAND] * 5, t0)                # establish STANDING
# same head drop as the table-sit, but the whole body shrinks (shoulder width
# collapses) — the signature of receding, which must veto the sit.
recede = [body(head_y=h, sh_y=h + 40, hip_y=360, sh_w=w)
          for h, w in [(170, 40), (210, 33), (245, 27), (265, 22),
                       (265, 18), (265, 16), (265, 15)]]
last, _ = feed(tr3, 3, recede, t1)
check("the shrink vetoes the head-only sit -> posture holds",
      last in (Posture.STANDING, Posture.WALKING), str(last))


print("\n4. standing UP behind a table (head rises, body steady) IS a stand")
tr4 = PostureTracker()
t0 = clock.now()
# establish SITTING with visible bent knees first…
sit_full = body(head_y=250, sh_y=310, hip_y=380, knee_y=380, ank_y=430)
_, t1 = feed(tr4, 4, [sit_full] * 5, t0)
check("seeded as sitting", tr4._state[("c", 4)].stable == Posture.SITTING,
      str(tr4._state[("c", 4)].stable))
# stand up: legs hidden by the desk again, head AND hips rise, shoulder width
# steady (standing up lifts the hips about one torso length).
standup = [body(head_y=h, sh_y=h + 60, hip_y=h + 130, sh_w=44)
           for h in (230, 190, 150, 120, 120, 120, 120)]
last, _ = feed(tr4, 4, standup, t1)
# The confirmed posture must leave SITTING; the live label may be WALKING while
# the stand-up motion is still in progress, which is itself an upright state.
check("the head-rise with legs hidden is read as standing up (not stuck sitting)",
      tr4._state[("c", 4)].stable == Posture.STANDING
      and last in (Posture.STANDING, Posture.WALKING), str(last))

print("\n4b. lifting the head off the desk while seated is NOT a stand")
tr4b = PostureTracker()
t0 = clock.now()
_, t1 = feed(tr4b, 41, [sit_full] * 5, t0)
lean = [body(head_y=h, sh_y=h + 60, hip_y=380 + (250 - h) // 4, sh_w=44)
        for h in (250, 220, 190, 160, 160, 160, 160)]    # head up, hips sink back
last, _ = feed(tr4b, 41, lean, t1)
check("head up with the hips going down: still sitting",
      tr4b._state[("c", 41)].stable == Posture.SITTING, str(tr4b._state[("c", 41)].stable))

print("\n4c. seated at a desk from the first sight (legs never seen)")
tr4c = PostureTracker()
t0 = clock.now()
desk = [body(head_y=250 + (i % 3), sh_y=310, hip_y=380, sh_w=44) for i in range(80)]
last, _ = feed(tr4c, 42, desk[:30], t0)                 # 3 s: not yet
check(f"before {settings.posture_hidden_sit_secs} s settled: no posture guessed",
      tr4c._state[("c", 42)].stable == Posture.UNKNOWN)
last, t2 = feed(tr4c, 42, desk[30:], t0 + timedelta(seconds=3.0))
check("upright, hips still, legs hidden for longer: SITTING (soft)",
      last == Posture.SITTING and tr4c._state[("c", 42)].soft)
stand_legs = body(head_y=150, sh_y=210, hip_y=300, knee_y=400, ank_y=490)
last, _ = feed(tr4c, 42, [stand_legs] * 6, t2)
check("...and replaced by the legs' own evidence when they show (standing)",
      tr4c._state[("c", 42)].stable == Posture.STANDING and not tr4c._state[("c", 42)].soft,
      str(tr4c._state[("c", 42)].stable))

print("\n4d. the head height is the person's own reference (walking behind furniture)")
# A: walking with the legs visible, then behind a table at the SAME head height,
# then stopping there — the head never came down, so never sitting.
tr4e = PostureTracker()
t0 = clock.now()
walk_legs = [body(head_y=150, sh_y=210, hip_y=300, knee_y=400, ank_y=490, cx=100 + 12 * i)
             for i in range(15)]
_, t1 = feed(tr4e, 44, walk_legs, t0)
check("A: walking with legs visible -> standing",
      tr4e._state[("c", 44)].stable == Posture.STANDING)
walk_hidden = [body(head_y=150, sh_y=210, hip_y=300, cx=280 + 12 * i) for i in range(15)]
stop_hidden = [body(head_y=150 + (i % 2), sh_y=210, hip_y=300, cx=460) for i in range(80)]
last, _ = feed(tr4e, 44, walk_hidden + stop_hidden, t1)
check("A: behind the table, same head height, stopped 8 s -> still standing",
      tr4e._state[("c", 44)].stable == Posture.STANDING, str(last))
# B: first seen already walking behind furniture, then stops at the same height.
tr4f = PostureTracker()
t0 = clock.now()
walker = [body(head_y=250, sh_y=310, hip_y=380, cx=150 + 12 * i, sh_w=44) for i in range(20)]
_, t1 = feed(tr4f, 45, walker, t0)
check("B: first seen walking behind furniture -> standing (people walk upright)",
      tr4f._state[("c", 45)].stable == Posture.STANDING and tr4f._state[("c", 45)].soft,
      str(tr4f._state[("c", 45)].stable))
still = [body(head_y=250 + (i % 2), sh_y=310, hip_y=380, cx=390, sh_w=44) for i in range(80)]
_, t2 = feed(tr4f, 45, still, t1)
check("B: ...then stops there 8 s at the same head height -> still standing, not sitting",
      tr4f._state[("c", 45)].stable == Posture.STANDING, str(tr4f._state[("c", 45)].stable))
# C: ...and then really sits down behind it: head AND hips come down.
sitdown = [body(head_y=h, sh_y=h + 60, hip_y=h + 130, cx=390, sh_w=44)
           for h in (270, 300, 330, 350, 350, 350, 350, 350)]
_, _ = feed(tr4f, 45, sitdown, t2)
check("C: ...a real sit-down behind the furniture (head + hips down) -> sitting",
      tr4f._state[("c", 45)].stable == Posture.SITTING, str(tr4f._state[("c", 45)].stable))
bad_first = [body(head_y=250, sh_y=310, hip_y=310, sh_w=44)]            # a hip 1 torso too high
seated = [body(head_y=250 + (i % 2), sh_y=310, hip_y=380, sh_w=44) for i in range(80)]
tr4h = PostureTracker()
last, _ = feed(tr4h, 47, bad_first + seated, clock.now())
check("one bad hip reading at a track's birth is not walking: seated -> sitting",
      tr4h._state[("c", 47)].stable == Posture.SITTING, str(tr4h._state[("c", 47)].stable))
typing = [body(head_y=250 + (i % 3) * 4, sh_y=310, hip_y=380, cx=200 + (i % 4) * 6, sh_w=44)
          for i in range(80)]
tr4g = PostureTracker()
last, _ = feed(tr4g, 46, typing, clock.now())
check("a seated worker's arms and head moving (hips put): sitting, not a walker",
      tr4g._state[("c", 46)].stable == Posture.SITTING, str(tr4g._state[("c", 46)].stable))


print("\n5. a single noisy first frame does not stamp a posture (a short window)")
tr5 = PostureTracker()
t0 = clock.now()
one = PoseEstimation(track_id=5, camera_id="c", frame_id=0, timestamp=t0,
                     keypoints=STAND)
tr5.update("c", 5, one, frame_h=FRAME_H)
check("one frame is not yet a committed stable posture",
      tr5._state[("c", 5)].stable == Posture.UNKNOWN,
      f"commit_frames={settings.posture_commit_frames}")
tr5.update("c", 5, PoseEstimation(track_id=5, camera_id="c", frame_id=1,
           timestamp=t0 + timedelta(seconds=0.1), keypoints=STAND),
           frame_h=FRAME_H)
check("a second agreeing frame 0.1 s later is not yet a window",
      tr5._state[("c", 5)].stable == Posture.UNKNOWN)
for k in range(2, 6):                           # agreeing frames up to +0.5 s
    tr5.update("c", 5, PoseEstimation(track_id=5, camera_id="c", frame_id=k,
               timestamp=t0 + timedelta(seconds=0.1 * k), keypoints=STAND),
               frame_h=FRAME_H)
check(f"agreeing frames that have held {settings.posture_confirm_secs} s commit it",
      tr5._state[("c", 5)].stable == Posture.STANDING)


print("\n6. seated FACING the camera: the thigh points at the lens")
from pose.posture_classifier import classify_frame   # noqa: E402
head = {0: (200, 150), 1: (191, 148), 2: (209, 148), 3: (185, 150), 4: (215, 150),
        5: (178, 200), 6: (222, 200), 11: (184, 300), 12: (216, 300)}
seated = {**head, **{13: (170, 335), 14: (230, 335), 15: (180, 440), 16: (220, 440)}}
standing = {**head, **{13: (180, 400), 14: (220, 400), 15: (184, 490), 16: (216, 490)}}
r = classify_frame(PoseEstimation(track_id=6, camera_id="c", frame_id=0,
                                  timestamp=clock.now(), keypoints=_kp(seated)))
check("short thigh + long shin, knee ~153 deg (read STANDING before): SITTING",
      r.posture == Posture.SITTING, f"{r.posture.value} knee {r.avg_knee_angle_deg:.0f}")
r = classify_frame(PoseEstimation(track_id=6, camera_id="c", frame_id=0,
                                  timestamp=clock.now(), keypoints=_kp(standing)))
check("thigh ~ shin, straight knee: STANDING", r.posture == Posture.STANDING, r.posture.value)
straight = {**head, **{13: (184, 335), 14: (216, 335), 15: (184, 440), 16: (216, 440)}}
r = classify_frame(PoseEstimation(track_id=6, camera_id="c", frame_id=0,
                                  timestamp=clock.now(), keypoints=_kp(straight)))
check("a short thigh with a dead-straight knee is not enough on its own",
      r.posture == Posture.STANDING, r.posture.value)

print("\n7. sitting down judged by the person's OWN standing height (plan 1C-a)")
# Office, 11-29 (S4): seated facing the camera, the head 0.6 torso lengths and
# the hips 0.2 below where they stood, the legs still reading "straight".
T = 165                                            # STAND's torso, shoulder to hip
FACING_SIT = body(head_y=100 + 0.6 * T, sh_y=165 + 0.75 * T, hip_y=330 + 0.2 * T,
                  knee_y=450 + 0.2 * T, ank_y=560)
tr = PostureTracker()
t0 = clock.now()
_, t = feed(tr, 70, [STAND] * 25, t0)             # stood still, upright, 2.5 s
got, t = feed(tr, 70, [FACING_SIT] * 10, t)
check("head and hips down at the same spot, legs straight: SITTING", got == Posture.SITTING,
      got.value)
got, t = feed(tr, 70, [STAND] * 15, t)
check("...and up again: STANDING", got == Posture.STANDING, got.value)

tr = PostureTracker()
_, t = feed(tr, 71, [STAND] * 25, t0)
no_head = [kp if i > 4 else Keypoint(x=0.0, y=0.0, confidence=0.0)
           for i, kp in enumerate(FACING_SIT)]
got, t = feed(tr, 71, [no_head] * 10, t)
check("the face not seen (shoulders stand in for the head): no sit", got != Posture.SITTING,
      got.value)

tr = PostureTracker()
_, t = feed(tr, 72, [STAND] * 25, t0)
s = 1.35                                           # walked closer: everything bigger, lower
CLOSER = body(head_y=100 * s + 60, sh_y=165 * s + 60, hip_y=330 * s + 60,
              knee_y=450 * s + 60, ank_y=560 * s + 60, sh_w=int(44 * s))
got, t = feed(tr, 72, [CLOSER] * 10, t)
check("walking toward the camera (the torso grows) is not a sit", got != Posture.SITTING,
      got.value)

print("\n8. walking ACROSS behind a desk is never a sit (owner, 2026-11-30)")
tr = PostureTracker()
_, t = feed(tr, 73, [STAND] * 25, t0)
walk = [body(head_y=100 + 0.6 * T, sh_y=165 + 0.75 * T, hip_y=330 + 0.2 * T,
             cx=200 + 30 * i) for i in range(1, 15)]  # head and hips low, legs hidden, 1.8 T/s
got, t = feed(tr, 73, walk, t)
check("travelling sideways with the head and hips low (legs hidden): not SITTING",
      got != Posture.SITTING, got.value)


if failures:
    print(f"\n{len(failures)} FAILED: " + "; ".join(failures))
    sys.exit(1)
print("\nAll posture-robustness checks passed.")
