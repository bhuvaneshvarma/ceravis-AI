"""
Local test for the scene-aware fall FSM (no TRT needed).

Run:  PYTHONPATH=edge python tests/test_fall_fsm.py
"""
from datetime import timedelta

from pose.pose_schema import Keypoint, PoseEstimation
from pose.posture_classifier import PostureTracker
from common import clock                       # noqa: E402


def _kp(coords: dict) -> list:
    out = []
    for i in range(17):
        if i in coords:
            x, y = coords[i]
            out.append(Keypoint(x=float(x), y=float(y), confidence=0.9))
        else:
            out.append(Keypoint(x=0.0, y=0.0, confidence=0.0))
    return out


STANDING = {0: (200, 100), 1: (195, 98), 2: (205, 98), 3: (190, 100), 4: (210, 100),
            5: (190, 150), 6: (210, 150), 11: (195, 300), 12: (205, 300),
            13: (195, 400), 14: (205, 400), 15: (195, 500), 16: (205, 500)}
# horizontal, head dropped near the floor (big y)
FALLEN = {0: (150, 460), 1: (148, 458), 2: (152, 458), 3: (145, 460), 4: (155, 460),
          5: (200, 450), 6: (210, 452), 11: (300, 450), 12: (310, 452),
          13: (360, 450), 14: (370, 452), 15: (420, 450), 16: (430, 452)}
# bending over: torso horizontal but head still HIGH (not near floor), slow
BENDING = {0: (200, 250), 1: (198, 248), 2: (202, 248), 3: (196, 250), 4: (204, 250),
           5: (200, 250), 6: (210, 252), 11: (300, 250), 12: (310, 252),
           13: (300, 360), 14: (310, 360), 15: (300, 460), 16: (310, 460)}

floor_q = lambda x, y: y >= 400          # floor zone = lower part of frame


def _feed(tracker, cam, tid, coords, t0, n, dt=0.1, fq=floor_q):
    t = t0
    fired = False
    for k in range(n):
        pose = PoseEstimation(track_id=tid, camera_id=cam, frame_id=k,
                              timestamp=t, keypoints=_kp(coords))
        tracker.update(cam, tid, pose, floor_query=fq)
        if tracker.confirm_fall(cam, tid):
            fired = True
        t = t + timedelta(seconds=dt)
    return fired, t


def test_fall_fires_immediately():
    # A fall must alert the INSTANT it is detected — right after the label
    # confirms (fall_confirmation_frames lasting fall_confirm_secs), with NO
    # immobility wait.
    from config.settings import settings
    tr = PostureTracker()
    t0 = clock.now()
    _, t1 = _feed(tr, "c", 1, STANDING, t0, 10)
    # feed FALLEN frame-by-frame and record WHEN it fires
    t = t1
    fired_at = 0
    for k in range(10):
        pose = PoseEstimation(track_id=1, camera_id="c", frame_id=k,
                              timestamp=t, keypoints=_kp(FALLEN))
        tr.update("c", 1, pose, floor_query=floor_q)
        if tr.confirm_fall("c", 1):
            fired_at = k + 1
            break
        t = t + timedelta(seconds=0.1)
    print(f"[immediate] fired after {fired_at} FALLEN frame(s)")
    assert fired_at, "a fall onto the floor must confirm"
    window = max(settings.fall_confirmation_frames,
                 int(round(settings.fall_confirm_secs / 0.1)) + 1)
    assert fired_at <= window, \
        "must fire as soon as the label confirms — no post-fall wait"
    print("[immediate] PASS")


def test_recovered_fall_still_fires():
    # Fell and immediately got back up (never lay still): still a fall.
    tr = PostureTracker()
    t0 = clock.now()
    _, t1 = _feed(tr, "c", 2, STANDING, t0, 10)
    fired, t2 = _feed(tr, "c", 2, FALLEN, t1, 5)     # brief — then up
    _feed(tr, "c", 2, STANDING, t2, 10)
    print(f"[recovered] confirmed={fired}")
    assert fired, "a fall the person recovered from must still alert"
    print("[recovered] PASS")


def test_bending_does_not_fire():
    # Floor zone present; bending keeps the head HIGH (outside the floor) — the
    # near-floor discriminator must keep it from firing.
    tr = PostureTracker()
    t0 = clock.now()
    _, t1 = _feed(tr, "c", 3, STANDING, t0, 10)
    fired, _ = _feed(tr, "c", 3, BENDING, t1, 45)
    print(f"[bending] confirmed={fired}")
    assert not fired, "bending over (head not near floor) must NOT confirm a fall"
    print("[bending] PASS")


def test_no_zone_horizontal_fires():
    # No floor zone drawn -> a confirmed horizontal whose hips dropped is taken
    # as a fall (fail loud), and it fires immediately (no hold).
    tr = PostureTracker()
    t0 = clock.now()
    no_ref = lambda x, y: None
    _, t1 = _feed(tr, "c", 4, STANDING, t0, 10, fq=no_ref)
    fired, _ = _feed(tr, "c", 4, FALLEN, t1, 6, fq=no_ref)
    print(f"[no-zone] confirmed={fired}")
    assert fired, "without a floor zone, a confirmed horizontal must alert"
    print("[no-zone] PASS")


# Seated at a desk, legs hidden, then slumping forward onto it: the torso goes
# horizontal but the hips stay on the seat (the bench's 42 false falls).
SEATED = {0: (200, 180), 1: (198, 178), 2: (202, 178), 3: (196, 180), 4: (204, 180),
          5: (195, 220), 6: (215, 220), 11: (200, 330), 12: (210, 330)}
SLUMPED = {0: (330, 300), 1: (328, 298), 2: (332, 298), 3: (326, 300), 4: (334, 300),
           5: (300, 305), 6: (305, 312), 11: (200, 330), 12: (210, 330)}


def test_slump_at_desk_is_not_a_level_fall():
    # Never seen seated (first sight, legs hidden): a forward lean onto a desk
    # with the hips on the seat is not a level fall — no hip descent.
    from pose.posture_classifier import Posture
    tr = PostureTracker()
    no_ref = lambda x, y: None
    _, t1 = _feed(tr, "c", 6, SEATED, clock.now(), 10, fq=no_ref)
    fired, t2 = _feed(tr, "c", 6, SLUMPED, t1, 60, fq=no_ref)
    pose = PoseEstimation(track_id=6, camera_id="c", frame_id=0, timestamp=t2,
                          keypoints=_kp(SLUMPED))
    label = tr.update("c", 6, pose, floor_query=no_ref).posture
    print(f"[slump] confirmed={fired} label={label.value}")
    assert not fired, "a lean onto a desk by someone not known seated is not a level fall"
    assert label != Posture.FALLEN, "and must not be labelled FALLEN either"
    print("[slump] PASS")


# ---- the other ways into a fall (owner, 2026-11-29) ------------------------
# Side-on, seated on a chair, knees bent (the knee angle reads SITTING).
SIT = {0: (200, 200), 1: (195, 198), 2: (205, 198), 3: (190, 200), 4: (210, 200),
       5: (178, 265), 6: (222, 265), 11: (184, 430), 12: (216, 430),
       13: (274, 440), 14: (306, 440), 15: (274, 560), 16: (306, 560)}
# ...then slumped forward onto the desk: torso ~70 deg, hips still on the seat,
# the head ahead of the body but above the hips.
SIT_SLUMP = {**SIT, 0: (420, 380), 1: (415, 378), 2: (425, 378), 3: (410, 380), 4: (430, 380),
             5: (345, 370), 6: (365, 378)}
# Bent at the waist, legs straight, hips at standing height, the HEAD BELOW THE
# HIPS (picking something up from the floor).
DEEP_BEND = {**STANDING, 0: (360, 380), 1: (356, 378), 2: (364, 378), 3: (352, 380),
             4: (368, 380), 5: (320, 325), 6: (340, 335)}
# Stooped over a cabinet, legs straight: torso level, the head ABOVE the hips.
STOOP = {**STANDING, 0: (340, 270), 1: (336, 268), 2: (344, 268), 3: (332, 270),
         4: (348, 270), 5: (320, 285), 6: (340, 292)}


def _upright_at(hip_y, x=200):
    """Upright, legs hidden (behind furniture), hips at (x, hip_y)."""
    return {0: (x, hip_y - 200), 1: (x - 5, hip_y - 202), 2: (x + 5, hip_y - 202),
            3: (x - 10, hip_y - 200), 4: (x + 10, hip_y - 200),
            5: (x - 10, hip_y - 150), 6: (x + 10, hip_y - 150),
            11: (x - 5, hip_y), 12: (x + 5, hip_y)}


def test_head_below_hips_held_is_a_fall():
    no_ref = lambda x, y: None
    tr = PostureTracker()
    _, t = _feed(tr, "c", 40, STANDING, clock.now(), 10, fq=no_ref)
    quick, t = _feed(tr, "c", 40, DEEP_BEND, t, 15, fq=no_ref)      # 1.5 s, then up
    _, t = _feed(tr, "c", 40, STANDING, t, 10, fq=no_ref)
    held, _ = _feed(tr, "c", 40, DEEP_BEND, t, 25, fq=no_ref)       # 2.5 s
    tr2 = PostureTracker()
    _, t = _feed(tr2, "c", 41, STANDING, clock.now(), 10, fq=no_ref)
    stoop, _ = _feed(tr2, "c", 41, STOOP, t, 100, fq=no_ref)        # 10 s, head above hips
    print(f"[head-low] 1.5 s={quick} 2.5 s={held} stoop 10 s={stoop}")
    assert not quick, "a quick pick-up (head below hips 1.5 s) is not a fall"
    assert held, "the head below the hips for 2 s is a fall"
    assert tr.fall_way("c", 40) == "head below the hips", tr.fall_way("c", 40)
    assert not stoop, "a stoop with the head above the hips is not a fall"
    print("[head-low] PASS")


def test_hips_at_floor_height_is_a_fall():
    # A slow slide down a wall: upright all the way, the hips 1.5 torso lengths
    # under the standing height after 5 s. A chair seat (0.8) is not a fall.
    no_ref = lambda x, y: None
    tr = PostureTracker()
    _, t = _feed(tr, "c", 42, STANDING, clock.now(), 10, fq=no_ref)
    fired = False
    for i in range(1, 51):
        f, t = _feed(tr, "c", 42, _upright_at(300 + 225 * i / 50), t, 1, fq=no_ref)
        fired = fired or f
    f, _ = _feed(tr, "c", 42, _upright_at(525), t, 20, fq=no_ref)
    slide = fired or f
    tr2 = PostureTracker()
    _, t = _feed(tr2, "c", 43, STANDING, clock.now(), 10, fq=no_ref)
    seat, _ = _feed(tr2, "c", 43, _upright_at(420), t, 60, fq=no_ref)
    # Walked to another spot (legs hidden behind desks: the standing height is
    # not renewed on the way), then sat where the floor is lower in the
    # picture — nearer a high camera: the hips a torso and a half below the old
    # standing height from perspective alone; not a fall (bench replay 18:51).
    tr3 = PostureTracker()
    _, t = _feed(tr3, "c", 45, STANDING, clock.now(), 10, fq=no_ref)
    walked = False
    for i in range(1, 16):
        f, t = _feed(tr3, "c", 45, _upright_at(300, 200 + 15 * i), t, 1, fq=no_ref)
        walked = walked or f
    sat, _ = _feed(tr3, "c", 45, _upright_at(525, 425), t, 30, fq=no_ref)
    print(f"[floor] slow slide={slide} chair seat={seat} walk-closer-then-sit={walked or sat}")
    assert slide, "the hips sinking to floor height is a fall, even upright and slow"
    assert tr.fall_way("c", 42) == "hips at floor height", tr.fall_way("c", 42)
    assert not seat, "sitting down on a chair is not a fall"
    assert not (walked or sat), "a standing height from before a walk is from another spot"
    print("[floor] PASS")


def test_seated_slump_held_is_a_fall():
    no_ref = lambda x, y: None
    tr = PostureTracker()
    _, t = _feed(tr, "c", 44, SIT, clock.now(), 20, fq=no_ref)
    brief, t = _feed(tr, "c", 44, SIT_SLUMP, t, 30, fq=no_ref)      # 3 s, then up
    _, t = _feed(tr, "c", 44, SIT, t, 20, fq=no_ref)
    held, _ = _feed(tr, "c", 44, SIT_SLUMP, t, 60, fq=no_ref)       # 6 s
    print(f"[seated-slump] 3 s={brief} 6 s={held}")
    assert not brief, "leaning onto the desk for 3 s is not a fall"
    assert held, "seated, slumped onto the desk for 5 s is a fall"
    assert tr.fall_way("c", 44) == "seated, slumped", tr.fall_way("c", 44)
    print("[seated-slump] PASS")


# Lying down on a sofa after sitting on it (lounge, 11-29 L1): the spine flat,
# head at the sofa arm, the legs up on the seat — level with the body.
LIE_SOFA = {0: (60, 420), 1: (58, 418), 2: (62, 418), 3: (55, 420), 4: (65, 420),
            5: (110, 405), 6: (115, 425), 11: (270, 425), 12: (275, 440),
            13: (360, 430), 14: (365, 445), 15: (450, 440), 16: (455, 452)}


def test_lying_down_on_a_sofa_is_way_e():
    no_ref = lambda x, y: None
    tr = PostureTracker()
    _, t = _feed(tr, "c", 46, SIT, clock.now(), 20, fq=no_ref)        # sat on the sofa
    lay, _ = _feed(tr, "c", 46, LIE_SOFA, t, 15, fq=no_ref)            # 1.5 s lying
    tr2 = PostureTracker()
    found, _ = _feed(tr2, "c", 47, LIE_SOFA, clock.now(), 30, fq=no_ref)  # first seen lying
    tr3 = PostureTracker()
    _, t = _feed(tr3, "c", 48, SIT, clock.now(), 20, fq=no_ref)
    slump, _ = _feed(tr3, "c", 48, SIT_SLUMP, t, 30, fq=no_ref)        # 3 s onto the desk
    print(f"[lying] lay down={lay} way={tr.fall_way('c', 46)!r} found lying={found} "
          f"desk slump 3 s={slump}")
    assert lay and tr.fall_way("c", 46) == "lying, the legs level", "lying down is way (e)"
    assert not found, "someone first seen already lying is no new fall"
    assert not slump, "a desk slump keeps its own 5 s rule: the shin hangs, it is not lying"
    print("[lying] PASS")


def test_fall_across_an_id_switch_fires():
    # The tracker swaps ids mid-fall: the new track is born lying down, but the
    # old track stood at that spot a moment ago — the hip drop still counts.
    tr = PostureTracker()
    no_ref = lambda x, y: None
    _, t1 = _feed(tr, "c", 7, STANDING, clock.now(), 10, fq=no_ref)
    fired, _ = _feed(tr, "c", 8, FALLEN, t1, 6, fq=no_ref)
    print(f"[id-switch] confirmed={fired}")
    assert fired, "a fall must survive a tracker id switch"
    print("[id-switch] PASS")


def test_neighbour_standing_beside_does_not_lend_height():
    # A person bends over (new track, born bent) right beside someone who keeps
    # standing: the standing neighbour is another person, not a lost id.
    from datetime import timedelta
    tr = PostureTracker()
    no_ref = lambda x, y: None
    t = clock.now()
    beside = {k: (x + 60, y - 80) for k, (x, y) in STANDING.items()}
    fired = False
    for k in range(30):
        for tid, coords in ((20, beside), (21, SLUMPED)):
            pose = PoseEstimation(track_id=tid, camera_id="c", frame_id=k,
                                  timestamp=t, keypoints=_kp(coords))
            tr.update("c", tid, pose, floor_query=no_ref)
            fired |= tr.confirm_fall("c", tid)
        t += timedelta(seconds=0.1)
    print(f"[neighbour] confirmed={fired}")
    assert not fired, "a neighbour still in view must not lend their hip height"
    print("[neighbour] PASS")


def test_found_lying_alone_does_not_fire():
    # Nobody was upright here within the window (already lying when first
    # seen — a bed, a sofa): no descent, no fall. The stillness rule owns a
    # person found lying still.
    tr = PostureTracker()
    no_ref = lambda x, y: None
    fired, _ = _feed(tr, "c", 9, FALLEN, clock.now(), 30, fq=no_ref)
    print(f"[found-lying] confirmed={fired}")
    assert not fired, "no observed descent -> not a fall"
    print("[found-lying] PASS")


def test_rolling_off_a_bed_fires():
    # Lying on a bed (horizontal, hips high) then rolling to the floor: the
    # horizontal streak never breaks, but the hips drop — a fall.
    lying_on_bed = {k: (x, y - 150) for k, (x, y) in FALLEN.items()}
    tr = PostureTracker()
    no_ref = lambda x, y: None
    before, t1 = _feed(tr, "c", 10, lying_on_bed, clock.now(), 20, fq=no_ref)
    fired, _ = _feed(tr, "c", 10, FALLEN, t1, 6, fq=no_ref)
    print(f"[bed-roll] on bed={before} rolled off={fired}")
    assert not before and fired, "lying on a bed is not a fall; rolling off it is"
    print("[bed-roll] PASS")


def test_hip_drop_off_restores_any_horizontal():
    from config.settings import settings
    old = settings.fall_min_hip_drop
    settings.fall_min_hip_drop = 0.0
    try:
        tr = PostureTracker()
        fired, _ = _feed(tr, "c", 11, FALLEN, clock.now(), 6, fq=lambda x, y: None)
    finally:
        settings.fall_min_hip_drop = old
    print(f"[drop-off] confirmed={fired}")
    assert fired, "FALL_MIN_HIP_DROP=0 must keep the old any-horizontal behaviour"
    print("[drop-off] PASS")


def test_require_near_floor_suppresses_no_zone():
    # With fall_require_near_floor=True and no zone, we can't prove near-floor,
    # so it must NOT fire (the opt-in stricter mode).
    from config.settings import settings
    tr = PostureTracker()
    t0 = clock.now()
    old = settings.fall_require_near_floor
    settings.fall_require_near_floor = True
    try:
        no_ref = lambda x, y: None
        fired, _ = _feed(tr, "c", 5, FALLEN, t0, 20, fq=no_ref)
    finally:
        settings.fall_require_near_floor = old
    print(f"[strict/no-zone] confirmed={fired}")
    assert not fired, "strict mode without a floor zone must not confirm"
    print("[strict/no-zone] PASS")


def test_departed_tracks_are_forgotten():
    # Track ids only grow; a track unseen for a minute must not be kept forever.
    tr = PostureTracker()
    t = clock.now()
    for k in range(600):
        _, t = _feed(tr, "c", 100 + k, STANDING, t, 2, dt=0.5)
    print(f"[forget] states kept={len(tr._state)} of 600 tracks")
    assert len(tr._state) < 200, "departed tracks must be dropped"
    print("[forget] PASS")


# ---- hidden hips, jitter and the torso angle ------------------------------
# The fall pose with the hips hidden (a duvet, a bed edge, a carer in front).
HIDDEN = {k: v for k, v in FALLEN.items() if k not in (11, 12)}
# The fall pose with the torso at 50 deg: a jittery read just under the 60 deg
# threshold (same shoulders and head, hips swung up).
JITTER = {**FALLEN, 11: (276.6, 514.3), 12: (286.6, 516.3)}


def _feed_seq(tracker, cam, tid, seq, t0, dt=0.1, fq=floor_q):
    """Feed one pose per entry; True if a fall fired on any of them."""
    t, fired = t0, False
    for coords in seq:
        f, t = _feed(tracker, cam, tid, coords, t, 1, dt=dt, fq=fq)
        fired = fired or f
    return fired, t


def test_hidden_hips_hold_the_streak():
    # One frame without hips used to END the horizontal streak, so a fall with
    # the hips hidden every other frame never confirmed.
    tr = PostureTracker()
    _, t1 = _feed(tr, "c", 20, STANDING, clock.now(), 10)
    fired, _ = _feed_seq(tr, "c", 20, [FALLEN, HIDDEN] * 4, t1)
    print(f"[hidden-hips] confirmed={fired}")
    assert fired, "hidden-hip frames must hold the streak, not end it"
    print("[hidden-hips] PASS")


def test_jitter_frame_holds_the_streak():
    tr = PostureTracker()
    _, t1 = _feed(tr, "c", 21, STANDING, clock.now(), 10)
    fired, _ = _feed_seq(tr, "c", 21, [FALLEN, JITTER] * 4, t1)
    print(f"[jitter] confirmed={fired}")
    assert fired, "a 50 deg jitter frame must hold the streak, not end it"
    print("[jitter] PASS")


def test_upright_frame_still_ends_the_streak():
    # Only a CLEAR upright frame ends a streak — and it still does.
    tr = PostureTracker()
    _, t1 = _feed(tr, "c", 22, STANDING, clock.now(), 10)
    fired, _ = _feed_seq(tr, "c", 22, [FALLEN, FALLEN, STANDING] * 3, t1)
    print(f"[upright-ends] confirmed={fired}")
    assert not fired, "an upright frame between must end the streak"
    print("[upright-ends] PASS")


def test_a_hold_expires():
    # Hidden for longer than fall_hold_secs: the unconfirmed streak is stale.
    from config.settings import settings
    tr = PostureTracker()
    _, t1 = _feed(tr, "c", 23, STANDING, clock.now(), 10)
    n = int(settings.fall_hold_secs / 0.1) + 5
    fired, _ = _feed_seq(tr, "c", 23, [FALLEN, FALLEN] + [HIDDEN] * n + [FALLEN], t1)
    print(f"[hold-expires] confirmed={fired}")
    assert not fired, "a streak held past fall_hold_secs must start again"
    print("[hold-expires] PASS")


def _angle(coords):
    from pose.posture_classifier import classify_frame
    pose = PoseEstimation(track_id=1, camera_id="c", frame_id=0,
                          timestamp=clock.now(), keypoints=_kp(coords))
    return classify_frame(pose).torso_angle_deg


def test_torso_angle():
    # Lying across the view with the right shoulder and the left hip hidden:
    # the old midpoint torso ran from one shoulder to the middle of the hips.
    across = {5: (200, 400), 11: (300, 400), 12: (300, 450), 0: (150, 400)}
    # Lying head toward the camera: the shoulders BELOW the hips in the image.
    toward = {0: (220, 500), 5: (200, 450), 6: (240, 450), 11: (200, 300), 12: (240, 300)}
    # Upright but foreshortened (a high camera): shoulders a little below hips.
    short = {0: (220, 290), 5: (200, 305), 6: (240, 305), 11: (200, 300), 12: (240, 300)}
    a, b, c = _angle(across), _angle(toward), _angle(short)
    print(f"[angle] across={a:.1f} head-toward-camera={b:.1f} foreshortened={c:.1f}")
    assert a >= 85.0, "a body lying across the view must read horizontal"
    assert b >= 90.0, "shoulders below the hips must not read upright"
    assert c <= 30.0, "a small upward hip offset is a foreshortened upright torso"
    print("[angle] PASS")


# ---- how low the body lies: the floor, a bed, a roll out of bed -------------
# Hips 1.27 torso lengths below standing (on the floor) / 0.61 (on a bed).
FLOOR = {k: (x, y + 40) for k, (x, y) in FALLEN.items()}
ON_BED = {k: (x, y - 60) for k, (x, y) in FALLEN.items()}
no_zone = lambda x, y: None


def _fall_drops(tr, cam, tid, coords, t, n):
    drops = []
    for _ in range(n):
        f, t = _feed(tr, cam, tid, coords, t, 1, fq=no_zone)
        if f:
            drops.append(tr.fall_drop(cam, tid))
    return drops, t


def test_height_a_body_lies_at():
    tr = PostureTracker()
    _, t = _feed(tr, "c", 30, STANDING, clock.now(), 10, fq=no_zone)
    floor, _ = _fall_drops(tr, "c", 30, FLOOR, t, 10)
    tr = PostureTracker()
    _, t = _feed(tr, "c", 31, STANDING, clock.now(), 10, fq=no_zone)
    bed, _ = _fall_drops(tr, "c", 31, ON_BED, t, 10)
    print(f"[height] floor={floor} bed={bed}")
    assert len(floor) == 1 and floor[0] >= 1.0, "on the floor: >= 1 torso below standing"
    assert len(bed) == 1 and bed[0] < 1.0, "on a bed: under 1 torso below standing"
    print("[height] PASS")


def test_rolling_out_of_bed_alerts_again():
    # Lay down on the bed (alerted at furniture height), then rolled out onto
    # the floor without ever sitting up: a fall, even inside the cooldown.
    tr = PostureTracker()
    _, t = _feed(tr, "c", 32, STANDING, clock.now(), 10, fq=no_zone)
    bed, t = _fall_drops(tr, "c", 32, ON_BED, t, 10)
    out, t = _fall_drops(tr, "c", 32, FLOOR, t, 30)
    print(f"[out-of-bed] on the bed={bed} rolled out={out}")
    assert len(bed) == 1 and bed[0] < 1.0
    assert len(out) == 1 and out[0] >= 1.0, "a roll from the bed to the floor alerts once"
    print("[out-of-bed] PASS")


def test_a_fall_through_bed_height_alerts_once():
    # Horizontal while still coming down (alerted at about bed height, 0.6
    # torso lengths below standing), landing on the floor 0.3 s later: one fall,
    # one alert, and its height is unknown (a fall wherever it is) — not "lying
    # on the bed, then rolled out" (bench 2026-11-29: alerted twice, 1 s apart).
    tr = PostureTracker()
    _, t = _feed(tr, "c", 34, STANDING, clock.now(), 10, fq=no_zone)
    drops = []
    for dy in (-110, -95, -80, -70, -60, -20, 20, 40, 40, 40, 40, 40, 40, 40):
        d, t = _fall_drops(tr, "c", 34, {k: (x, y + dy) for k, (x, y) in FALLEN.items()}, t, 1)
        drops += d
    print(f"[landing] alerts={drops}")
    assert drops == [None], "one fall passing through bed height is one alert, height unknown"
    print("[landing] PASS")


def _rule_alerts(zone):
    """Through FallRule (with the enricher): stood, lay down on a bed (bed
    height), then went on down to the floor. The events that go out."""
    from types import SimpleNamespace as NS
    from common.zone_resolver import ZoneResolver
    from events.event_enricher import EventEnricher
    from rules.fall_rule import FallRule
    drawn = [] if zone is None else [{"camera_id": "c", "zone_name": zone,
                                      "polygon": [[0, 0], [999, 0], [999, 999], [0, 999]]}]
    zones = ZoneResolver(NS(get_for_camera=lambda cam: drawn))
    tr = PostureTracker()
    recs = {}
    track = NS(track_id=40, bbox=NS(x1=100, y1=300, x2=450, y2=500))
    ctx = NS(posture_tracker=tr,
             postures=NS(get_all=lambda: {"c": recs}),
             tracks=NS(get=lambda cam: NS(tracks=[track])),
             frames=NS(get=lambda cam: None),
             fresh_tracks=lambda now: {}, is_person=lambda cam, t: True)
    rule = FallRule(zone_resolver=zones)
    enricher = EventEnricher(camera_config=NS(get_by_id=lambda cam: None),
                             zone_resolver=zones)
    out, t = [], clock.now()
    for coords, n in ((STANDING, 10), (ON_BED, 10), (FLOOR, 30)):
        for k in range(n):
            tr.update("c", 40, PoseEstimation(track_id=40, camera_id="c", frame_id=k,
                                              timestamp=t, keypoints=_kp(coords)),
                      floor_query=no_zone)
            recs[40] = NS(timestamp=t, torso_angle_deg=90.0)
            out += [enricher.enrich(e, ctx).event_type for e in rule.evaluate(ctx)]
            t = t + timedelta(seconds=0.1)
    return out


def test_one_fall_one_alert_through_the_rule():
    # The machine alerts twice when a body first read at bed height then lies
    # at floor height. With no rest place there, the first was already a fall:
    # the second is the SAME fall and is not sent (bench 2026-12-09 and 12-14:
    # one fall, two alerts 1 s apart). On a bed, lying down then rolling out
    # is two alerts: "lying down", then the fall.
    none = _rule_alerts(None)
    bed = _rule_alerts("Bed")
    print(f"[one-alert] no rest zone={none} bed={bed}")
    assert none == ["fall"], "one fall, one alert"
    assert bed == ["lying_down", "fall"], "lying on the bed, then rolled out: both"
    print("[one-alert] PASS")


# ---- lost from view while down (bench 2026-11-29: no box while on the floor) --
def _vanish_fires(tr, cam, tid, at):
    """The fall rule's tick at `at`: mark the lost-while-down, then drain."""
    tr.check_vanished(at)
    return tr.confirm_fall(cam, tid)


def test_lost_with_the_head_below_the_hips_is_a_fall():
    # V1: going down, two frames with the head below the hips (too few for a
    # level fall), then no skeleton at all: one fall, once, after the gap.
    no_ref = lambda x, y: None
    tr = PostureTracker()
    _, t = _feed(tr, "c", 50, STANDING, clock.now(), 10, fq=no_ref)
    seen, t = _feed(tr, "c", 50, FALLEN, t, 2, fq=no_ref)
    early = _vanish_fires(tr, "c", 50, t + timedelta(seconds=0.8))
    fired = _vanish_fires(tr, "c", 50, t + timedelta(seconds=1.6))
    again = _vanish_fires(tr, "c", 50, t + timedelta(seconds=3.0))
    # lost while upright (walked behind furniture): nothing
    tr2 = PostureTracker()
    _, t2 = _feed(tr2, "c", 51, STANDING, clock.now(), 10, fq=no_ref)
    upright = _vanish_fires(tr2, "c", 51, t2 + timedelta(seconds=2.0))
    # lost at the picture's edge (leaving the view, not lost): nothing
    tr3 = PostureTracker()
    t3 = clock.now()
    for coords in [STANDING] * 10 + [FALLEN] * 2:
        tr3.update("c", 52, PoseEstimation(track_id=52, camera_id="c", frame_id=0, timestamp=t3,
                                           keypoints=_kp(coords)), frame_h=1000, frame_w=440)
        t3 += timedelta(seconds=0.1)
    edge = _vanish_fires(tr3, "c", 52, t3 + timedelta(seconds=2.0))
    print(f"[lost-down] seen={seen} 0.8 s={early} 1.6 s={fired} again={again} "
          f"upright={upright} edge={edge}")
    assert not seen and not early, "two frames are not a level fall, and the gap is too short"
    assert fired and not again, "lost with the head below the hips is a fall, once"
    assert not upright, "lost while upright is not a fall"
    assert not edge, "lost at the picture's edge is someone leaving"
    print("[lost-down] PASS")


def test_found_down_where_someone_was_lost_is_a_fall():
    # V2: lost while upright (the fall itself in the gap), then a new track
    # already down at the same spot: that new track's fall.
    no_ref = lambda x, y: None
    tr = PostureTracker()
    _, t = _feed(tr, "c", 60, STANDING, clock.now(), 10, fq=no_ref)
    found, _ = _feed(tr, "c", 61, FALLEN, t + timedelta(seconds=2.0), 1, fq=no_ref)
    # reborn upright (a tracker switch while walking): nothing
    tr2 = PostureTracker()
    _, t2 = _feed(tr2, "c", 62, STANDING, clock.now(), 10, fq=no_ref)
    up, _ = _feed(tr2, "c", 63, STANDING, t2 + timedelta(seconds=2.0), 1, fq=no_ref)
    # down, but the other was lost 6 s before — or is still in view
    tr3 = PostureTracker()
    _, t3 = _feed(tr3, "c", 64, STANDING, clock.now(), 10, fq=no_ref)
    late, _ = _feed(tr3, "c", 65, FALLEN, t3 + timedelta(seconds=6.0), 1, fq=no_ref)
    tr4 = PostureTracker()
    _, t4 = _feed(tr4, "c", 66, STANDING, clock.now(), 10, fq=no_ref)
    near, _ = _feed(tr4, "c", 67, FALLEN, t4 + timedelta(seconds=0.2), 1, fq=no_ref)
    print(f"[found-down] found={found} upright={up} 6 s later={late} other still in view={near}")
    assert found, "a person found down where someone was just lost is a fall"
    assert not up and not late and not near
    print("[found-down] PASS")


def test_lost_then_found_down_is_one_alert():
    # V1 for the lost track, then V2 for its successor at the same spot: the
    # same fall — one alert.
    no_ref = lambda x, y: None
    tr = PostureTracker()
    _, t = _feed(tr, "c", 70, STANDING, clock.now(), 10, fq=no_ref)
    _, t = _feed(tr, "c", 70, FALLEN, t, 2, fq=no_ref)
    v1 = _vanish_fires(tr, "c", 70, t + timedelta(seconds=1.6))
    v2, _ = _feed(tr, "c", 71, FALLEN, t + timedelta(seconds=1.9), 1, fq=no_ref)
    print(f"[one-alert] lost={v1} found={v2}")
    assert v1 and not v2, "one fall across a tracker switch is one alert"
    print("[one-alert] PASS")


def test_standing_elsewhere_is_no_reference():
    # Last seen standing far across the room: perspective alone shifts the
    # height, so the reference is not used (the enricher then keeps a fall).
    far = {k: (x + 400, y) for k, (x, y) in ON_BED.items()}
    tr = PostureTracker()
    _, t = _feed(tr, "c", 33, STANDING, clock.now(), 10, fq=no_zone)
    drops, _ = _fall_drops(tr, "c", 33, far, t, 10)
    print(f"[far-reference] drops={drops}")
    assert drops == [None], "a standing height from elsewhere must not be trusted"
    print("[far-reference] PASS")


# ---- the rest-zone decision (events/event_enricher.py) ---------------------
def test_rest_zone_decision():
    from types import SimpleNamespace
    from common.zone_resolver import ZoneResolver
    from config.settings import settings
    from events.event_enricher import EventEnricher
    from schemas.event import Event

    track = SimpleNamespace(track_id=7, bbox=SimpleNamespace(x1=0, y1=0, x2=10, y2=10))
    ctx = SimpleNamespace(
        tracks=SimpleNamespace(get=lambda cam: SimpleNamespace(tracks=[track])),
        frames=SimpleNamespace(get=lambda cam: None),
        fresh_tracks=lambda now: {}, is_person=lambda cam, t: True)
    cams = SimpleNamespace(get_by_id=lambda cam: None)

    def decide(zone, below):
        drawn = [] if zone is None else [{"camera_id": "c", "zone_name": zone,
                                          "polygon": [[0, 0], [99, 0], [99, 99], [0, 99]]}]
        zones = SimpleNamespace(get_for_camera=lambda cam: drawn)
        enricher = EventEnricher(camera_config=cams, zone_resolver=ZoneResolver(zones))
        ev = Event(event_id="e", event_type="fall", camera_id="c", room_name="Bedroom",
                   timestamp=clock.now().isoformat(), track_id=7, below_standing=below)
        ev = enricher.enrich(ev, ctx)
        return ev.event_type, ev.severity

    cases = [
        ("Bed", 0.6, ("lying_down", "warning")),     # lying ON the bed
        ("Sofa", 0.8, ("lying_down", "warning")),
        ("Bed", 1.4, ("fall", "critical")),          # out of bed, on the floor
        ("Bed", None, ("fall", "critical")),         # height unknown: a fall
        ("Bedroom floor", 0.6, ("fall", "critical")),  # not a rest place
        ("Sofa floor", 0.6, ("fall", "critical")),   # named as a floor
        ("Chair", 0.6, ("fall", "critical")),        # chair: no longer a rest place
        ("Lounge", 0.6, ("fall", "critical")),       # a room name, not furniture
        ("Bench", 0.6, ("fall", "critical")),
        (None, 0.6, ("fall", "critical")),           # no zone
    ]
    for zone, below, want in cases:
        got = decide(zone, below)
        print(f"[rest-zone] {zone!r:16} below={below}: {got}")
        assert got == want, f"{zone!r} at {below}: {got} != {want}"
    snaps = {s.strip() for s in settings.cloud_snapshot_event_types.split(",")}
    assert "lying_down" in snaps, "lying down is sent as a snapshot"
    print("[rest-zone] PASS")


if __name__ == "__main__":
    test_fall_fires_immediately()
    test_recovered_fall_still_fires()
    test_bending_does_not_fire()
    test_no_zone_horizontal_fires()
    test_require_near_floor_suppresses_no_zone()
    test_slump_at_desk_is_not_a_level_fall()
    test_head_below_hips_held_is_a_fall()
    test_hips_at_floor_height_is_a_fall()
    test_seated_slump_held_is_a_fall()
    test_lying_down_on_a_sofa_is_way_e()
    test_fall_across_an_id_switch_fires()
    test_neighbour_standing_beside_does_not_lend_height()
    test_found_lying_alone_does_not_fire()
    test_rolling_off_a_bed_fires()
    test_hip_drop_off_restores_any_horizontal()
    test_departed_tracks_are_forgotten()
    test_hidden_hips_hold_the_streak()
    test_jitter_frame_holds_the_streak()
    test_upright_frame_still_ends_the_streak()
    test_a_hold_expires()
    test_torso_angle()
    test_height_a_body_lies_at()
    test_rolling_out_of_bed_alerts_again()
    test_a_fall_through_bed_height_alerts_once()
    test_one_fall_one_alert_through_the_rule()
    test_lost_with_the_head_below_the_hips_is_a_fall()
    test_found_down_where_someone_was_lost_is_a_fall()
    test_lost_then_found_down_is_one_alert()
    test_standing_elsewhere_is_no_reference()
    test_rest_zone_decision()
    print("ALL FALL-FSM TESTS PASSED")
