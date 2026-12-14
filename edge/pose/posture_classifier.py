from __future__ import annotations

"""
Posture classification from 17-keypoint (COCO) pose.

Output: one of {STANDING, SITTING, WALKING, FALLEN, UNKNOWN}.

Method (deterministic, no ML):

  1. Torso-vertical angle from mid-shoulder -> mid-hip.
     A near-vertical torso (< 30 deg from vertical) plus knees roughly
     below hips ==> upright (standing or walking).
     A torso > 60 deg from vertical (i.e. close to horizontal) plus
     the centroid having dropped quickly in the recent window ==> FALLEN.

  2. Knee angle (hip-knee-ankle). Knee around 90 deg with the hip-to-knee
     vertical drop being short ==> SITTING.

  3. Walking = STANDING with centroid motion > threshold over a 1.5s
     window, evaluated by PostureTracker (stateful, per track_id).

Why this works for elderly care:
  - Pose is already FP16 TRT, runs at settings.pose_fps — almost free downstream.
  - Hysteresis + N-frame confirmation prevents flicker (sitting->fallen
    on a single noisy frame is rejected).
  - Doesn't depend on a perfect bounding box, only on the keypoint
    geometry the pose model and the tracker already give us per track.

Confidence is a calibration factor: keypoints with conf < 0.2 are
treated as missing and their joint contributes only to the absent-flag.
"""

import logging
import math
import statistics
from collections import defaultdict, deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import Enum

from config.settings import settings
from pose.pose_schema import PoseEstimation
from common import clock


logger = logging.getLogger("pose")


# ---- COCO indices ----------------------------------------------------
NOSE = 0
LEFT_EYE, RIGHT_EYE = 1, 2
LEFT_EAR, RIGHT_EAR = 3, 4
LEFT_SHOULDER, RIGHT_SHOULDER = 5, 6
LEFT_HIP, RIGHT_HIP = 11, 12
LEFT_KNEE, RIGHT_KNEE = 13, 14
LEFT_ANKLE, RIGHT_ANKLE = 15, 16

_MIN_KP_CONF = 0.20
_EDGE = 0.03        # a skeleton this close to the picture's edge is leaving it


class Posture(str, Enum):
    STANDING = "standing"
    SITTING = "sitting"
    WALKING = "walking"
    FALLEN = "fallen"
    UNKNOWN = "unknown"


@dataclass(slots=True, frozen=True)
class PostureResult:
    posture: Posture
    confidence: float                # 0..1
    torso_angle_deg: float           # 0 = perfectly vertical
    avg_knee_angle_deg: float        # 180 = straight legs
    centroid_xy: tuple[float, float]
    # Per-frame body scale in pixels (shoulder->hip torso length, or the
    # keypoint vertical extent as a fallback). Used to make walking motion
    # scale-invariant — a chair-roll near the camera and a stride across a
    # far room then compare on the same footing.
    body_ref_px: float = 1.0
    # Head reference point's image-y (nose/eyes/ears, fallback shoulder). The
    # tracker watches this rise/fall to corroborate sit<->stand transitions —
    # the first thing that moves when standing up is the head going up.
    head_y: float = 0.0
    head_x: float = 0.0              # head image-x — for the floor point-in-polygon test
    legs_visible: bool = True        # a full hip-knee-ankle leg was confidently seen
    truncated_bottom: bool = False   # the body is CUT OFF at the frame's bottom edge
    # A POSTURE-INVARIANT scale (shoulder width, fallback head width): unlike the
    # torso, it does not shorten when the person sits, so its shrinking/growing
    # cleanly means the person is walking away from / toward the camera. This is
    # what separates a real sit-down from a recede when the legs are hidden.
    span_px: float = 1.0
    # Mid-hip image point: the pivot that stays put when a person bends over or
    # slumps onto a desk, and drops to the ground when they fall.
    hip_x: float = 0.0
    hip_y: float = 0.0
    # The head itself was seen (nose / eyes / ears); False = head_y is the
    # shoulders' fallback, which must never read as the head going down.
    head_seen: bool = True
    # The lowest knee / ankle seen below the hips, in torso lengths (None: no
    # leg joint seen) — lying has the legs level with the body.
    legs_drop: float | None = None
    shin_drop: float | None = None       # an ankle below its knee (None: no pair seen)


# =====================================================================
# Geometry helpers
# =====================================================================

def _avg_point(pts: list[tuple[float, float, float]]) -> tuple[float, float, float] | None:
    """Average list of (x, y, conf) where conf above the floor."""
    xs, ys, cs = [], [], []
    for x, y, c in pts:
        if c >= _MIN_KP_CONF:
            xs.append(x); ys.append(y); cs.append(c)
    if not xs:
        return None
    return sum(xs) / len(xs), sum(ys) / len(ys), sum(cs) / len(cs)


def _angle_deg(a: tuple[float, float], b: tuple[float, float],
               c: tuple[float, float]) -> float:
    """Angle ABC in degrees at vertex B (0..180)."""
    bax, bay = a[0] - b[0], a[1] - b[1]
    bcx, bcy = c[0] - b[0], c[1] - b[1]
    dot = bax * bcx + bay * bcy
    nA = math.hypot(bax, bay); nC = math.hypot(bcx, bcy)
    if nA == 0 or nC == 0:
        return 0.0
    cos = max(-1.0, min(1.0, dot / (nA * nC)))
    return math.degrees(math.acos(cos))


def _angle_from_vertical(top: tuple[float, float],
                         bottom: tuple[float, float]) -> float:
    """Angle the line (top -> bottom) makes with the image-vertical axis."""
    dx = bottom[0] - top[0]
    dy = bottom[1] - top[1]
    if dx == 0 and dy == 0:
        return 0.0
    # Image y grows downward; vertical = (0, 1)
    return abs(math.degrees(math.atan2(abs(dx), abs(dy))))


def _torso_angle(kps, shoulder, hip, span: float) -> float:
    """The torso's angle from UPRIGHT: 0 = shoulders straight above the hips,
    90 = horizontal, up to 180 = inverted (shoulders below the hips).

    Built from SAME-SIDE vectors (left shoulder -> left hip, right -> right),
    averaged: averaging the two shoulders and the two hips separately turns a
    left-shoulder / right-hip pair into a diagonal "torso" (a body lying across
    the view at 90 deg read 70.7 deg). Only when no same-side pair is confident
    are the midpoints used.

    Direction counts: a body lying head-toward-the-camera shows its shoulders
    BELOW its hips in the image, which the unsigned angle read as upright. A
    small upward hip offset (under 0.3 shoulder widths) is a foreshortened,
    near-vertical torso, not an inverted one, and keeps its unsigned reading."""
    vecs = [(kps[h][0] - kps[sh][0], kps[h][1] - kps[sh][1])
            for sh, h in ((LEFT_SHOULDER, LEFT_HIP), (RIGHT_SHOULDER, RIGHT_HIP))
            if kps[sh][2] >= _MIN_KP_CONF and kps[h][2] >= _MIN_KP_CONF]
    if vecs:
        vx = sum(v[0] for v in vecs) / len(vecs)
        vy = sum(v[1] for v in vecs) / len(vecs)
    else:
        vx, vy = hip[0] - shoulder[0], hip[1] - shoulder[1]
    if vx == 0 and vy == 0:
        return 0.0
    if vy < 0 and -vy < 0.3 * span:
        vy = -vy                       # foreshortened, not inverted
    return math.degrees(math.atan2(abs(vx), vy))


# =====================================================================
# Per-frame classification (stateless)
# =====================================================================

def classify_frame(pose: PoseEstimation, frame_h: int = 0) -> PostureResult:
    kps = [(k.x, k.y, k.confidence) for k in pose.keypoints]

    shoulder = _avg_point([kps[LEFT_SHOULDER], kps[RIGHT_SHOULDER]])
    hip = _avg_point([kps[LEFT_HIP], kps[RIGHT_HIP]])
    knee = _avg_point([kps[LEFT_KNEE], kps[RIGHT_KNEE]])
    ankle = _avg_point([kps[LEFT_ANKLE], kps[RIGHT_ANKLE]])

    if shoulder is None or hip is None:
        return PostureResult(Posture.UNKNOWN, 0.0, 0.0, 0.0, (0.0, 0.0), 1.0, 0.0)

    sx, sy, _ = shoulder
    hx, hy, _ = hip

    # Head reference (top of the body): nose/eyes/ears, fallback to shoulders.
    head = _avg_point([kps[NOSE], kps[LEFT_EYE], kps[RIGHT_EYE],
                       kps[LEFT_EAR], kps[RIGHT_EAR]])
    head_y = head[1] if head is not None else sy
    head_x = head[0] if head is not None else sx

    # Centroid for motion tracking
    xs = [k.x for k in pose.keypoints if k.confidence >= _MIN_KP_CONF]
    ys = [k.y for k in pose.keypoints if k.confidence >= _MIN_KP_CONF]
    centroid = (sum(xs) / len(xs), sum(ys) / len(ys)) if xs else (0.0, 0.0)

    # Body scale: torso length, falling back to the keypoint vertical extent
    # if shoulders/hips are nearly coincident (heavy foreshortening).
    body_ref = math.hypot(sx - hx, sy - hy)
    if body_ref < 1.0:
        body_ref = (max(ys) - min(ys)) if ys else 1.0
    body_ref = max(body_ref, 1.0)
    # How far the lowest knee / ankle seen lies below the hips (torso lengths):
    # about 2-3 standing or seated (the feet are on the floor), under 1 lying
    # (the legs are level with the body) — None when no leg joint is seen.
    legs = [kps[i][1] for i in (LEFT_KNEE, RIGHT_KNEE, LEFT_ANKLE, RIGHT_ANKLE)
            if kps[i][2] > _MIN_KP_CONF]
    legs_drop = (max(legs) - hy) / body_ref if legs else None
    # ...and how far an ankle hangs below its knee: about a shin length seated
    # (even slumped onto a desk), little when the legs lie on a sofa or a bed.
    shins = [(kps[a][1] - kps[k][1]) / body_ref
             for k, a in ((LEFT_KNEE, LEFT_ANKLE), (RIGHT_KNEE, RIGHT_ANKLE))
             if kps[k][2] > _MIN_KP_CONF and kps[a][2] > _MIN_KP_CONF]
    shin_drop = max(shins) if shins else None

    # Posture-invariant scale for the recede/approach guard (see PostureResult):
    # shoulder width, then head width, and only then the torso as a last resort.
    def _span(a, b) -> float:
        return (math.hypot(a[0] - b[0], a[1] - b[1])
                if a[2] >= _MIN_KP_CONF and b[2] >= _MIN_KP_CONF else 0.0)
    span = _span(kps[LEFT_SHOULDER], kps[RIGHT_SHOULDER])
    if span < 1.0:
        span = _span(kps[LEFT_EAR], kps[RIGHT_EAR])
    if span < 1.0:
        span = _span(kps[LEFT_EYE], kps[RIGHT_EYE])
    if span < 1.0:
        span = body_ref
    span = max(span, 1.0)
    torso_ang = _torso_angle(kps, shoulder, hip, span)

    # Knee angle (hip-knee-ankle) — a JOINT angle, so it is view-invariant: it
    # reads the same whether the camera is level or ceiling-mounted at a tilt.
    # This is the primary sit/stand cue. present[] also tells us whether the
    # legs are actually visible.
    knee_ang = 180.0
    present: list[float] = []
    if knee is not None and ankle is not None:
        k_left = _angle_deg(
            (kps[LEFT_HIP][0], kps[LEFT_HIP][1]),
            (kps[LEFT_KNEE][0], kps[LEFT_KNEE][1]),
            (kps[LEFT_ANKLE][0], kps[LEFT_ANKLE][1]),
        ) if kps[LEFT_HIP][2] > _MIN_KP_CONF and kps[LEFT_KNEE][2] > _MIN_KP_CONF \
            and kps[LEFT_ANKLE][2] > _MIN_KP_CONF else None
        k_right = _angle_deg(
            (kps[RIGHT_HIP][0], kps[RIGHT_HIP][1]),
            (kps[RIGHT_KNEE][0], kps[RIGHT_KNEE][1]),
            (kps[RIGHT_ANKLE][0], kps[RIGHT_ANKLE][1]),
        ) if kps[RIGHT_HIP][2] > _MIN_KP_CONF and kps[RIGHT_KNEE][2] > _MIN_KP_CONF \
            and kps[RIGHT_ANKLE][2] > _MIN_KP_CONF else None
        present = [a for a in (k_left, k_right) if a is not None]
        if present:
            knee_ang = sum(present) / len(present)

    # Thigh / shin length in the IMAGE, per visible leg. Standing, both are
    # vertical and foreshortened alike by the camera's tilt, so the ratio stays
    # near its anatomical ~1.1 at any camera height. Seated FACING the camera,
    # the thigh points at the lens and shrinks (to ~1.1 x tan(tilt)) while the
    # shin stays vertical — and the 2D knee angle then reads nearly straight.
    def _leg_ratio(h, k, a):
        if min(kps[h][2], kps[k][2], kps[a][2]) <= _MIN_KP_CONF:
            return None
        shin = math.hypot(kps[a][0] - kps[k][0], kps[a][1] - kps[k][1])
        return math.hypot(kps[k][0] - kps[h][0], kps[k][1] - kps[h][1]) / max(shin, 1.0)
    ratios = [r for r in (_leg_ratio(LEFT_HIP, LEFT_KNEE, LEFT_ANKLE),
                          _leg_ratio(RIGHT_HIP, RIGHT_KNEE, RIGHT_ANKLE)) if r is not None]
    thigh_shin = sum(ratios) / len(ratios) if ratios else None

    # ---- decision tree (view-invariant) ---------------------------
    fall_thr = settings.fall_torso_angle_deg

    # Strong fall: torso is closer to horizontal than to vertical.
    if torso_ang >= fall_thr:
        return PostureResult(Posture.FALLEN, 0.85, torso_ang, knee_ang,
                             centroid, body_ref, head_y, head_x,
                             legs_visible=bool(present), span_px=span, hip_x=hx, hip_y=hy,
                             head_seen=head is not None, legs_drop=legs_drop,
                             shin_drop=shin_drop)

    # Decide sit vs stand ONLY when the legs are actually visible (knee joint
    # angle available). Bent knees => sitting, straight => standing — or a
    # thigh foreshortened toward the camera with a not-quite-straight knee:
    # someone seated facing the camera. Bench (2026-09-29, people near the
    # camera, labelled by eye): sofa sitters read "standing" at knee 149-170
    # deg with thigh/shin 0.57-0.82; standing/walking people 1.02-1.70.
    if present:
        foreshortened = (thigh_shin is not None
                         and thigh_shin < settings.posture_sit_thigh_shin_max
                         and knee_ang < settings.posture_sit_max_knee_deg)
        if knee_ang < 140.0 or foreshortened:
            return PostureResult(Posture.SITTING, 0.80, torso_ang, knee_ang,
                                 centroid, body_ref, head_y, head_x,
                                 legs_visible=True, span_px=span, hip_x=hx, hip_y=hy,
                             head_seen=head is not None, legs_drop=legs_drop,
                             shin_drop=shin_drop)
        return PostureResult(Posture.STANDING, 0.75, torso_ang, knee_ang,
                             centroid, body_ref, head_y, head_x,
                             legs_visible=True, span_px=span, hip_x=hx, hip_y=hy,
                             head_seen=head is not None, legs_drop=legs_drop,
                             shin_drop=shin_drop)

    # Legs NOT visible: two very different reasons, and the tracker must tell
    # them apart (see PostureTracker.update):
    #   CUT OFF at the frame's bottom edge (walking out) -> HOLD; never a sit.
    #   HIDDEN by furniture, body well inside frame       -> a head drop is a sit.
    # The bottom of the visible body reaching the frame edge is what separates
    # them; with no frame height known, truncation is simply unclaimed (False)
    # and the tracker falls back to holding.
    lowest_y = max(ys) if ys else 0.0
    truncated = (frame_h > 0
                 and lowest_y >= frame_h * (1.0 - settings.posture_truncation_margin_frac))
    return PostureResult(Posture.UNKNOWN, 0.40, torso_ang, knee_ang,
                         centroid, body_ref, head_y, head_x,
                         legs_visible=False, truncated_bottom=truncated,
                         span_px=span, hip_x=hx, hip_y=hy,
                             head_seen=head is not None, legs_drop=legs_drop,
                             shin_drop=shin_drop)


def _held(streak: int, since, ts, frames: int, secs: float) -> bool:
    """A streak confirms only when it has both enough frames AND has lasted
    `secs` — a short window, whatever the pose rate."""
    return (streak >= frames and since is not None
            and (ts - since).total_seconds() >= secs)


def _run(run: tuple | None, on: bool, ts) -> tuple | None:
    """A run of skeletons showing one sign: (since, frames, last), None once
    broken. Frames with the body hidden are skipped by the caller; a sign seen
    again only after more than fall_hold_secs starts a new run (as a level
    streak does)."""
    if not on:
        return None
    if run is None or (ts - run[2]).total_seconds() > settings.fall_hold_secs:
        return (ts, 1, ts)
    return (run[0], run[1] + 1, ts)


# (e) lying: the longest gap between lying frames that still continues a run
# (a frame of jitter); the 11-29 office skeletons were swept at this value.
_LYING_GAP_SECS = 0.6


def _run_held(run: tuple | None, ts, secs: float) -> bool:
    return run is not None and _held(run[1], run[0], ts,
                                     settings.fall_confirmation_frames, secs)


# =====================================================================
# Per-track stateful tracker — adds walking + N-frame fall confirmation
# =====================================================================

@dataclass(slots=True)
class _TrackState:
    last_postures: deque
    last_centroids: deque        # (ts, x, y, body_ref_px)
    last_heads: deque            # (ts, head_y, body_ref_px)
    last_hips: deque             # (ts, hip_x, hip_y, body_ref_px) — fall descent
    fall_streak: int = 0
    walk_streak: int = 0
    stable: Posture = Posture.UNKNOWN   # last CONFIRMED sit/stand/fall posture
    sit_stand_streak: int = 0           # frames of corroborated sit<->stand transition
    commit_base: Posture = Posture.UNKNOWN   # candidate for the FIRST sit/stand commit
    commit_streak: int = 0              # agreeing frames toward that first commit
    occluded_streak: int = 0            # head-only sit/stand (legs hidden) toward a switch
    # When each streak began: a streak confirms only once it has ALSO lasted a
    # minimum time (_held), so a burst of fast frames cannot decide.
    fall_since: datetime | None = None
    walk_since: datetime | None = None
    sit_stand_since: datetime | None = None
    commit_since: datetime | None = None
    occluded_since: datetime | None = None
    # Legs hidden, no posture yet: where the hips were when they last moved,
    # and since when they have stayed (the seated-at-furniture read) — or the
    # streak of upright walking (the walking-behind-furniture read).
    still_anchor: tuple | None = None
    still_since: datetime | None = None
    move_streak: int = 0
    move_since: datetime | None = None
    soft: bool = False                  # stable was inferred with the legs hidden
    # ---- the ONE fall machine (label depth = alert depth, no wait) ----
    fall_down: bool = False              # DOWN: streak-confirmed horizontal (label)
    fall_alerted: bool = False           # latch: one alert per fall episode
    fall_confirmed_pending: bool = False # a fall to emit (drained by confirm_fall)
    fall_last: datetime | None = None    # the streak's last horizontal frame
    fall_peak: tuple | None = None       # (highest hip y, torso px) frozen at the streak's start
    fall_drop: float | None = None       # at the alert: hips below the standing height (torso lengths)
    fall_deeper: bool = False            # this alert: from furniture height down to the floor
    fall_way: str = ""                   # this alert: which way in fired (the log's proof)
    stand_hip: tuple | None = None       # (hip x, hip y, torso px) the last time seen standing
    stand_hip_at: datetime | None = None # ...and when
    walked_at: datetime | None = None    # last labelled WALKING
    born: datetime | None = None         # first pose seen for this track
    # The other ways into a fall (_fall_cues): each a run (since, frames) of
    # skeletons that show it, and the DOWN they raise together.
    upright_at: datetime | None = None   # last seen upright, head well above the hips
    head_low: tuple | None = None        # (b) head below the hips
    floor: tuple | None = None           # (c) hips at floor height
    slump: tuple | None = None           # (d) seated, torso tipped
    lying: tuple | None = None           # (e) the spine flat, the legs level
    floor_x: float = 0.0                 # (c) where the hips were when that run began
    cue_down: bool = False
    # Lost from view while down (check_vanished / _found_down): the last frame
    # with the head below a tipped torso, whether the last skeleton touched the
    # picture's edge (a person leaving, not lost), and that the check was made.
    down_at: datetime | None = None
    at_edge: bool = False
    vanish_done: bool = False
    # Sitting read from the person's OWN upright height (_own_sit): their
    # still, upright samples (ts, head y, hip y, hip x, torso px), and since
    # when the drop from them has held.
    upright: deque = field(default_factory=lambda: deque(maxlen=96))
    own_sit_since: datetime | None = None
    # ...and their standing pose when they sat down (the _own_ref tuple), for
    # reading the stand-up the same way (_own_stand); None while standing.
    seat_ref: tuple | None = None
    own_stand_since: datetime | None = None


class PostureTracker:
    """
    Folds per-frame PostureResult into a smoothed posture stream
    per (camera_id, track_id).

    Adds:
      - WALKING: STANDING + centroid motion > threshold over window
      - FALLEN: N consecutive horizontal frames lasting >= fall_confirm_secs
      - Cooldown so we don't re-emit FALLEN within fall_cooldown_secs

    Every change is decided over a short WINDOW, never a single frame: a new
    posture needs its frame count AND posture_confirm_secs (a fall,
    fall_confirm_secs). Frame counts alone meant 0.25 s at 12 poses/s but 0.7 s
    at 4.5, and the pose rate varies with load and with the people in view.

    The head, centroid and posture histories are TIME windows too: they hold
    far more samples than any window needs, and every check reads the samples
    of its own window (_window_start). Held to 8 samples, the 1.5 s head window
    was 0.6 s at 12 poses/s — a sit-down taking 2-4 s never showed the head
    drop it needs, and the label stayed STANDING (bench, 2026-11-29).
    """

    HISTORY = 64         # ~5 s at pose rate: covers walking_motion_window_secs
    HIP_HISTORY = 64     # ~5 s at pose rate: covers fall_descent_window_secs
    STALE_SECS = 60.0    # a track unseen this long is gone (ids never repeat)

    def __init__(self) -> None:
        self._state: dict[tuple[str, int], _TrackState] = defaultdict(
            lambda: _TrackState(
                last_postures=deque(maxlen=self.HISTORY),
                last_centroids=deque(maxlen=self.HISTORY),
                last_heads=deque(maxlen=self.HISTORY),
                last_hips=deque(maxlen=self.HIP_HISTORY),
            )
        )
        self._last_fall: dict[tuple[str, int], datetime] = {}
        self._updates = 0

    def update(
        self,
        camera_id: str,
        track_id: int,
        pose: PoseEstimation,
        floor_query=None,          # callable(head_x, head_y) -> bool|None, or None
        frame_h: int = 0,          # AI frame height — lets the classifier see truncation
        frame_w: int = 0,          # AI frame width — a skeleton at the edge is leaving
    ) -> PostureResult:
        self._updates += 1
        if self._updates % 512 == 0:
            self._forget_stale(pose.timestamp)
        st = self._state[(camera_id, track_id)]
        raw = classify_frame(pose, frame_h)
        self._note_down(camera_id, track_id, st, raw, pose, frame_w, frame_h)

        st.last_postures.append(raw.posture)
        st.last_centroids.append((pose.timestamp, *raw.centroid_xy, raw.body_ref_px))
        # Only remember a REAL head reading — a degenerate frame (no torso/head)
        # reports head_y=0, which would look like the head leaping to the top of
        # the image and poison the head-shift transition cues.
        if raw.head_y > 0.0:
            st.last_heads.append((pose.timestamp, raw.head_y,
                                  raw.body_ref_px, raw.span_px))
        if st.born is None:
            st.born = pose.timestamp
        if raw.hip_y > 0.0:
            st.last_hips.append((pose.timestamp, raw.hip_x, raw.hip_y, raw.body_ref_px))

        # The ONE fall machine: the DOWN state is the FALLEN label the UI and
        # rules read AND the alert trigger — the moment a fall is detected it is
        # raised (confirm_fall), with no post-fall wait. Same signal, one depth.
        self._update_fall_fsm(camera_id, track_id, st, raw, pose.timestamp, floor_query)

        def out(posture: Posture) -> PostureResult:
            return PostureResult(posture, raw.confidence, raw.torso_angle_deg,
                                 raw.avg_knee_angle_deg, raw.centroid_xy,
                                 raw.body_ref_px, raw.head_y, raw.head_x)

        # ---- fall label from the FSM (highest priority) -------------
        if st.fall_down or st.cue_down:
            st.stable = Posture.FALLEN
            return out(Posture.FALLEN)

        # ---- sit/stand with transition evidence --------------------
        # A confident SITTING/STANDING only OVERRIDES the confirmed state when
        # corroborated: the head must rise (to stand) or fall (to sit) by a
        # fraction of body length, sustained for N frames. UNKNOWN frames (e.g.
        # legs left the frame) HOLD the confirmed state — so a small shift while
        # seated can no longer flip the label to standing.
        ts = pose.timestamp
        before = st.stable
        base = raw.posture if raw.posture in (Posture.STANDING, Posture.SITTING) else None
        if base is not None:
            st.still_anchor = None
            if st.stable in (Posture.UNKNOWN, Posture.FALLEN) or st.soft:
                # (A SITTING inferred from hidden legs is replaced by the legs'
                # own evidence as soon as they are seen, like a first commit.)
                # First commit needs a few AGREEING frames, so one foreshortened
                # (ceiling-mounted) knee read can't stamp a wrong starting posture
                # that then has to be corroborated back off.
                if base == st.commit_base and st.commit_streak:
                    st.commit_streak += 1
                else:
                    st.commit_streak, st.commit_since = 1, ts
                st.commit_base = base
                if _held(st.commit_streak, st.commit_since, ts,
                         settings.posture_commit_frames, settings.posture_confirm_secs):
                    st.stable = base
                    st.commit_streak = 0
                    st.soft = False
                st.sit_stand_streak = 0
            elif base == st.stable:
                st.sit_stand_streak = 0
            elif self._head_supports(st, st.stable, base) and not self._receding(st):
                if st.sit_stand_streak == 0:
                    st.sit_stand_since = ts
                st.sit_stand_streak += 1
                if _held(st.sit_stand_streak, st.sit_stand_since, ts,
                         settings.posture_transition_confirm_frames,
                         settings.posture_confirm_secs):
                    st.stable = base
                    st.sit_stand_streak = 0
            else:
                st.sit_stand_streak = 0
            st.occluded_streak = 0
        elif (raw.legs_visible is False and not raw.truncated_bottom
                and st.stable == Posture.UNKNOWN):
            # No posture yet and the legs are HIDDEN by furniture (a desk, a
            # table, a sofa arm), body inside the frame (bench, 2026-09-29: 13 of
            # 14 seated office workers stayed UNKNOWN for a whole minute).
            # Moving upright = STANDING (people walk upright); settled upright =
            # SITTING. Either is soft: the legs' own evidence replaces it when
            # they show. From there on the person's OWN head height is the
            # reference: walking behind a table and stopping keeps the head
            # where it was — standing — and a real sit-down behind it drops the
            # head and the hips (the switch below needs both).
            want = self._hidden_posture(st, raw, ts)
            if want is not None:
                st.stable = want
                st.soft = True
        elif (raw.legs_visible is False and not raw.truncated_bottom
                and st.stable in (Posture.STANDING, Posture.SITTING)):
            # Legs HIDDEN by furniture (a table/desk), body well inside the frame:
            # the knee cue is gone, so read sit<->stand from the HEAD's vertical
            # shift alone — the case that was stuck reporting STANDING forever.
            want = self._occluded_transition(st, raw)
            if want is not None and want != st.stable:
                if st.occluded_streak == 0:
                    st.occluded_since = ts
                st.occluded_streak += 1
                if _held(st.occluded_streak, st.occluded_since, ts,
                         settings.posture_transition_confirm_frames,
                         settings.posture_confirm_secs):
                    st.stable = want
                    st.occluded_streak = 0
                    st.soft = False           # a seen head + hip movement
            else:
                st.occluded_streak = 0
        else:
            # UNKNOWN because the legs are CUT OFF at the frame edge (walking out)
            # or no anchor yet: HOLD the confirmed posture, never guess a sit.
            st.sit_stand_streak = 0
            st.occluded_streak = 0                # no head motion -> don't switch

        # Sitting down facing the camera or far away: the legs say "standing"
        # (or nothing), but the head and the hips went down from where this
        # person stood, at the same spot (owner, 2026-11-29; plan 1C-a).
        if st.stable == Posture.STANDING and self._own_sit(st, raw, ts):
            st.stable, st.soft = Posture.SITTING, False
            st.sit_stand_streak = st.occluded_streak = 0
        # Nobody sits down while the whole body travels ACROSS the picture:
        # walking behind a desk hides the legs and the hips' guess wanders, and
        # a passer-by read as SITTING (owner, 2026-11-30). Sideways travel at
        # the walking speed vetoes every way into a sit; a sit-down moves the
        # body DOWN, not across, so it is never vetoed, however quick.
        if (st.stable == Posture.SITTING and before != Posture.SITTING
                and self._travelling_across(st, raw)):
            st.stable = before
            st.sit_stand_streak = st.occluded_streak = 0
        if st.stable == Posture.SITTING:
            if before != Posture.SITTING and st.seat_ref is None and len(st.upright) >= 3:
                st.seat_ref = self._own_ref(st)    # sat down by another path
            if self._own_stand(st, raw, ts):
                st.stable, st.soft = Posture.STANDING, False
                st.sit_stand_streak = st.occluded_streak = 0
        if st.stable != Posture.SITTING:
            st.seat_ref, st.own_stand_since = None, None

        # A horizontal frame the fall machine did not confirm is not FALLEN.
        stable = (st.stable if st.stable != Posture.UNKNOWN
                  else Posture.UNKNOWN if raw.posture == Posture.FALLEN else raw.posture)

        # The person's own standing height, for telling a fall onto the floor
        # from lying down on a bed or a sofa (fall_drop) — from frames that are
        # upright themselves, never the first frames of a fall still labelled
        # standing.
        if (stable == Posture.STANDING and raw.posture == Posture.STANDING
                and raw.hip_y > 0.0):
            st.stand_hip = (raw.hip_x, raw.hip_y, raw.body_ref_px)
            st.stand_hip_at = ts

        # ---- walking: confirmed standing + sustained, scale-normalized motion
        if stable == Posture.STANDING:
            if self._is_moving(st, raw):
                if st.walk_streak == 0:
                    st.walk_since = ts
                st.walk_streak += 1
            else:
                st.walk_streak = 0
            if _held(st.walk_streak, st.walk_since, ts,
                     settings.walking_confirm_frames, settings.posture_confirm_secs):
                st.walked_at = ts
                return out(Posture.WALKING)
        else:
            st.walk_streak = 0

        return out(stable)

    # ---- transition helpers -----------------------------------------
    # The same spot, for the own-height sit: the hips moved less than this many
    # torso lengths sideways, and the torso did not grow by more than this
    # (growing = walking toward the camera, which also lowers the head).
    _OWN_SIT_SIDE = 1.0
    _OWN_SIT_GROW = 1.1

    def _own_sit(self, st: _TrackState, raw: PostureResult, ts) -> bool:
        """A confirmed-standing person has SAT DOWN by their own upright height:
        for posture_own_sit_secs the head is posture_own_sit_head_drop and the
        hips posture_own_sit_hip_drop torso lengths below where they stood still
        and upright (posture_own_ref_secs), at the same spot, with the torso
        upright — not yet at floor height (that is a fall, way (c)).

        The reference is the HIGHEST recent upright head (the top fifth of the
        samples), so sitting down slowly never drags it down with the person.
        Measured on the 11-29 office session: sitting facing the camera drops
        the head 0.6 torso lengths and the hips only 0.2 — the knees never bend
        in the picture, and the legs' rule read those sits as standing."""
        usable = raw.head_seen and raw.hip_y > 0.0 and raw.body_ref_px > 1.0
        upright = usable and raw.torso_angle_deg < 20.0 and st.walk_streak == 0
        horizon = settings.posture_own_ref_secs
        while st.upright and (ts - st.upright[0][0]).total_seconds() > horizon:
            st.upright.popleft()
        if upright and (not st.upright or raw.head_y <= self._own_ref(st)[0]
                        + 0.3 * raw.body_ref_px):
            st.upright.append((ts, raw.head_y, raw.hip_y, raw.hip_x, raw.body_ref_px))
        if not usable or len(st.upright) < 3:
            st.own_sit_since = None
            return False
        head, hip, hip_x, torso = self._own_ref(st)
        down = (raw.head_y - head >= settings.posture_own_sit_head_drop * torso
                and settings.posture_own_sit_hip_drop * torso <= raw.hip_y - hip
                < settings.fall_floor_drop * torso
                and abs(raw.hip_x - hip_x) < self._OWN_SIT_SIDE * torso
                and raw.body_ref_px <= self._OWN_SIT_GROW * torso
                and raw.torso_angle_deg < settings.posture_hidden_sit_max_torso_deg)
        if not down:
            st.own_sit_since = None
            return False
        st.own_sit_since = st.own_sit_since or ts
        if (ts - st.own_sit_since).total_seconds() < settings.posture_own_sit_secs:
            return False
        st.own_sit_since = None
        st.seat_ref = (head, hip, hip_x, torso)
        st.upright.clear()                 # seated now: a new reference when up again
        return True

    def _own_stand(self, st: _TrackState, raw: PostureResult, ts) -> bool:
        """A seated person is UP again: for posture_own_sit_secs the head is back
        within posture_own_stand_head_frac torso lengths of the height they
        stood at before sitting down, the hips back above their seat height,
        at the same spot, the torso upright — the stand-up read by the person's
        own height, as the sit-down was (owner, 2026-11-30: a standing person
        far away stayed "sitting" with the legs hidden behind a desk)."""
        ref = st.seat_ref
        if ref is None or not raw.head_seen or raw.hip_y <= 0.0:
            st.own_stand_since = None
            return False
        head, hip, hip_x, torso = ref
        up = (raw.head_y - head <= settings.posture_own_stand_head_frac * torso
              and raw.hip_y - hip < settings.posture_own_sit_hip_drop * torso
              and abs(raw.hip_x - hip_x) < self._OWN_SIT_SIDE * torso
              and raw.body_ref_px <= self._OWN_SIT_GROW * torso
              and raw.torso_angle_deg < 20.0)
        if not up:
            st.own_stand_since = None
            return False
        st.own_stand_since = st.own_stand_since or ts
        if (ts - st.own_stand_since).total_seconds() < settings.posture_own_sit_secs:
            return False
        st.own_stand_since = None
        return True

    @staticmethod
    def _own_ref(st: _TrackState) -> tuple[float, float, float, float]:
        """(head y, hip y, hip x, torso px) of the highest upright fifth."""
        top = sorted(st.upright, key=lambda s: s[1])[:max(3, len(st.upright) // 5)]
        mid = lambda i: statistics.median(s[i] for s in top)   # noqa: E731
        return mid(1), mid(2), mid(3), mid(4)

    def _hidden_posture(self, st: _TrackState, raw: PostureResult, ts) -> Posture | None:
        """No posture yet, legs hidden: STANDING once the HIPS have been
        travelling (walking — arms and head moving at a desk do not move the
        hips) for the confirm window, SITTING once upright and settled
        (_settled_hidden); None until either has held."""
        if raw.torso_angle_deg >= settings.posture_hidden_sit_max_torso_deg:
            st.still_anchor, st.move_streak = None, 0
            return None
        if self._hip_travel(st) >= settings.posture_hidden_walk_travel / 2.0:
            st.still_anchor = None
            if st.move_streak == 0:
                st.move_since = ts
            st.move_streak += 1
            return (Posture.STANDING if _held(st.move_streak, st.move_since, ts,
                                              settings.walking_confirm_frames,
                                              settings.posture_confirm_secs) else None)
        st.move_streak = 0
        return Posture.SITTING if self._settled_hidden(st, raw, ts) else None

    @staticmethod
    def _settled_hidden(st: _TrackState, raw: PostureResult, ts) -> bool:
        """The hips (else the keypoint centroid) have stayed within
        posture_hidden_sit_max_move torso-lengths for posture_hidden_sit_secs
        (the caller has checked the person is upright)."""
        x, y = (raw.hip_x, raw.hip_y) if raw.hip_y > 0.0 else raw.centroid_xy
        a = st.still_anchor
        if (a is None or math.hypot(x - a[0], y - a[1])
                > settings.posture_hidden_sit_max_move * max(raw.body_ref_px, 1.0)):
            st.still_anchor, st.still_since = (x, y), ts
            return False
        return (ts - st.still_since).total_seconds() >= settings.posture_hidden_sit_secs

    @staticmethod
    def _window_start(hist: deque, secs: float | None = None):
        """The oldest sample within `secs` (default walking_motion_window_secs)
        of the newest.
        The motion window is TIME, not a frame count: with the GPU loaded, pose
        ran ~4.5 frames/s per camera, the last HISTORY samples spanned ~1.8 s,
        and every check demanding oldest-to-newest <= 1.5 s failed — sit/stand
        and walking never switched (bench, 2026-09-24)."""
        t_new = hist[-1][0]
        span = settings.walking_motion_window_secs if secs is None else secs
        return next(x for x in hist if (t_new - x[0]).total_seconds() <= span)

    def _is_moving(self, st: _TrackState, raw: PostureResult) -> bool:
        """Scale-normalized centroid speed over the window, with a pixel floor."""
        if len(st.last_centroids) < 2:
            return False
        t_old, x_old, y_old, _ = self._window_start(st.last_centroids)
        t_new, x_new, y_new, _ = st.last_centroids[-1]
        dt = max((t_new - t_old).total_seconds(), 1e-3)
        disp = math.hypot(x_new - x_old, y_new - y_old)
        speed_frac = (disp / dt) / max(raw.body_ref_px, 1.0)     # body-lengths / sec
        return (speed_frac >= settings.walking_motion_body_fraction
                and disp >= settings.walking_min_pixels)

    def _travelling_across(self, st: _TrackState, raw: PostureResult) -> bool:
        """Sideways keypoint-centre speed over the motion window at least the
        walking bar (torso lengths a second, with the pixel floor)."""
        if len(st.last_centroids) < 2:
            return False
        t_old, x_old, _y, _ = self._window_start(st.last_centroids)
        t_new, x_new, _y, _ = st.last_centroids[-1]
        dt = max((t_new - t_old).total_seconds(), 1e-3)
        disp = abs(x_new - x_old)
        return ((disp / dt) / max(raw.body_ref_px, 1.0) >= settings.walking_motion_body_fraction
                and disp >= settings.walking_min_pixels)

    def _head_supports(self, st: _TrackState,
                       from_posture: Posture, to_posture: Posture) -> bool:
        """True if head vertical motion corroborates the sit<->stand change:
        head rising (image-y decreasing) supports sit->stand; falling supports
        stand->sit. Normalized by body length so it is distance-independent."""
        if len(st.last_heads) < 2:
            return False
        t_old, y_old, _, _ = self._window_start(st.last_heads)
        t_new, y_new, ref_new, _ = st.last_heads[-1]
        if (t_new - t_old).total_seconds() <= 0:
            return False
        dy_frac = (y_new - y_old) / max(ref_new, 1.0)    # +ve = head moved DOWN
        thr = settings.posture_transition_head_frac
        if from_posture == Posture.SITTING and to_posture == Posture.STANDING:
            return dy_frac <= -thr                        # head moved UP
        if from_posture == Posture.STANDING and to_posture == Posture.SITTING:
            return dy_frac >= thr                         # head moved DOWN
        return False

    def _scale_ratio(self, st: _TrackState) -> float:
        """Body-scale new/old over the head window: >1 approaching the camera,
        <1 receding. 1.0 when there isn't enough history to tell."""
        if len(st.last_heads) < 2:
            return 1.0
        span_old = self._window_start(st.last_heads)[3]
        span_new = st.last_heads[-1][3]
        return (span_new / span_old) if span_old > 1.0 else 1.0

    def _receding(self, st: _TrackState) -> bool:
        """The person is walking AWAY — their whole body shrinks and their head
        slides down the image, which must NOT be read as sitting down."""
        return self._scale_ratio(st) < (1.0 - settings.posture_recede_shrink_frac)

    def _occluded_transition(self, st: _TrackState,
                             raw: PostureResult) -> Posture | None:
        """Sit<->stand inferred from the HEAD, for when a table/desk hides the
        legs so no knee angle exists — corroborated by the HIPS moving the same
        way (standing up lifts the hips ~one torso length; lifting the head off
        a desk or leaning back while seated moves the head, not the hips: bench
        2026-09-29, head up 0.40 torso with the hips going DOWN 0.23). Guarded
        against approach/recede — both move the head vertically without any
        change of posture."""
        if len(st.last_heads) < 2:
            return None
        t_old, y_old, _, _ = self._window_start(st.last_heads)
        t_new, y_new, ref_new, _ = st.last_heads[-1]
        if (t_new - t_old).total_seconds() <= 0:
            return None
        if raw.torso_angle_deg >= settings.fall_torso_angle_deg:
            return None                                   # not upright — fall owns this
        dy_frac = (y_new - y_old) / max(ref_new, 1.0)     # +ve = head moved DOWN
        thr = settings.posture_occluded_sit_head_frac
        scale = self._scale_ratio(st)
        recede = settings.posture_recede_shrink_frac
        hip = settings.posture_occluded_hip_frac
        hip_dy = self._hip_shift(st)
        if (dy_frac >= thr and scale >= (1.0 - recede)       # head DOWN, not receding
                and (hip_dy is None or hip_dy >= hip)):      # ...and the hips came down
            return Posture.SITTING
        if (dy_frac <= -thr and scale <= (1.0 + recede)      # head UP, not approaching
                and (hip_dy is None or hip_dy <= -hip)):     # ...and the hips went up
            return Posture.STANDING
        return None

    def _hip_travel(self, st: _TrackState) -> float:
        """How far the hips travelled in BOTH halves of the motion window (the
        smaller of the two), in torso lengths. Walking moves the hips all the
        way through; one bad hip estimate at a track's birth (bench, 2026-09-29:
        a seated man's first hip a torso too high, conf 0.23) is a single jump,
        inside one half only."""
        if len(st.last_hips) < 3:
            return 0.0
        half = settings.walking_motion_window_secs / 2.0
        _ta, xa, ya, _ = self._window_start(st.last_hips)
        _tm, xm, ym, _ = self._window_start(st.last_hips, half)
        _tb, xb, yb, ref = st.last_hips[-1]
        ref = max(ref, 1.0)
        return min(math.hypot(xm - xa, ym - ya), math.hypot(xb - xm, yb - ym)) / ref

    def _hip_shift(self, st: _TrackState) -> float | None:
        """Vertical hip movement over the motion window in torso lengths
        (+ = down), or None with too little hip history."""
        if len(st.last_hips) < 2:
            return None
        t_old, _x0, y_old, _r0 = self._window_start(st.last_hips)
        t_new, _x1, y_new, ref = st.last_hips[-1]
        if (t_new - t_old).total_seconds() <= 0:
            return None
        return (y_new - y_old) / max(ref, 1.0)

    # ---- the ONE fall FSM -------------------------------------------
    def _update_fall_fsm(self, camera_id: str, track_id: int, st: _TrackState,
                         raw: PostureResult, ts: datetime, floor_query) -> None:
        """Single owner of the fall signal — detection IS the alert, no wait:

          DOWN   — N consecutive ~horizontal frames (fall_confirmation_frames)
                   lasting >= fall_confirm_secs, whose HIPS dropped on the way (_hip_drop): the FALLEN posture
                   label update() returns (monitor dot, rules). Latched for the
                   rest of the horizontal streak, so lying still stays FALLEN.
          ALERT  — the SAME DOWN, at/near the ground, raised the INSTANT it is
                   seen (confirm_fall drains it). Falls are prioritised: a person
                   who fell and is already moving or getting back up has still
                   fallen, so we alert on detection and never wait for a post-fall
                   immobility hold. Latched so one fall episode = one alert
                   (confirm_fall's cooldown is the backstop).

        The near-floor check is the ONE discriminator kept, to separate a fall
        (head drops to the ground) from bending over (torso horizontal but head
        still high) — draw a floor zone so that check has teeth. With no floor
        zone drawn a confirmed horizontal is taken as a fall (fail loud).

        Only a CLEAR upright frame ends a streak. A frame with no torso (hips
        or shoulders hidden by a duvet, a bed edge, a carer) and a frame in the
        jitter band just under the angle threshold are no evidence either way:
        they HOLD the streak — a streak not yet confirmed for at most
        fall_hold_secs since its last horizontal frame, a confirmed DOWN until
        the person is seen upright. The pre-fall hip height is frozen when the
        streak begins, so hidden frames cannot let it slide out of the
        fall_descent_window_secs window."""
        # ---- DOWN: the label-level state ----------------------------
        no_torso = raw.hip_y <= 0.0
        if raw.posture == Posture.FALLEN:      # torso ~horizontal this frame
            if st.fall_streak == 0:
                st.fall_since = ts
                st.fall_peak = self._hip_peak(camera_id, track_id, st, raw, ts)
            st.fall_streak += 1
            st.fall_last = ts
        elif no_torso or raw.torso_angle_deg >= (settings.fall_torso_angle_deg
                                                 - settings.fall_angle_hysteresis_deg):
            if (st.fall_streak and not st.fall_down and st.fall_last is not None
                    and (ts - st.fall_last).total_seconds() > settings.fall_hold_secs):
                st.fall_streak, st.fall_peak = 0, None      # a stale, unconfirmed streak
        else:                                  # clearly upright: the streak ends
            st.fall_streak, st.fall_peak = 0, None
            st.fall_down = False
        if (_held(st.fall_streak, st.fall_since, ts, settings.fall_confirmation_frames,
                  settings.fall_confirm_secs) and not st.fall_down and not no_torso):
            need = settings.fall_min_hip_drop
            st.fall_down = need <= 0 or self._hip_drop(camera_id, track_id, st, raw, ts) >= need
        cue = self._fall_cues(camera_id, track_id, st, raw, ts)
        if no_torso:
            return                             # no head/hip to judge: change nothing

        near = floor_query(raw.head_x, raw.head_y) if floor_query is not None else None
        near_ok = (near is True) or (near is None and not settings.fall_require_near_floor)

        # ---- immediate, prioritised trigger -------------------------
        # fall_drop: how low the body lies, for telling the floor from a bed or
        # a sofa (the enricher's rest-zone decision) — None ("cannot tell", so
        # a fall) when the hips are still coming down: the alert is raised the
        # instant the body is horizontal, often before it has landed, and a
        # height read mid-fall is not where it ends. A DOWN that was alerted
        # lying at furniture height (ON the bed) and now lies at floor height
        # is a new fall — rolled out of bed — and alerts again, once; a fall
        # alerted mid-way down never does (bench 2026-11-29: one fall in the
        # office alerted twice, 1 s apart). FallRule sends that second alert
        # only when the first went out as "lying down" (2026-12-09/14: with no
        # rest zone drawn the first was already a fall, and one fall still
        # alerted twice, 1 s apart). The near-floor check gates only the
        # level body: the other ways in are about the head and the hips.
        if (st.fall_down and near_ok) or cue:
            below = self._below_standing(st, raw)
            deeper = (st.fall_alerted and st.fall_drop is not None and below is not None
                      and st.fall_drop < settings.rest_lying_max_drop <= below)
            if not st.fall_alerted or deeper:  # rising edge of a fall episode…
                st.fall_alerted = True
                # (a roll out of bed is read on the floor: its height is known)
                st.fall_drop = below if deeper or not self._landing(st, ts) else None
                st.fall_deeper = deeper
                st.fall_way = ("level body, hips came down" if st.fall_down and near_ok
                               else self._cue_way(st, ts))
                st.fall_confirmed_pending = True   # …alert NOW
        else:
            st.fall_alerted = False            # got up / only bending -> re-arm

    # ---- lost from view while down -------------------------------------
    # The detector loses a person face-down on the floor or lying behind a
    # chair, often for the whole time they are down (bench, 2026-11-29, three
    # falls: no box at all for 2-5 s, even at a 0.10 threshold, and the pose
    # model on a crop of the spot found nothing either); the tracker then gives
    # them a new id as they get up. The fall machine never had its frames. Two
    # signs around such a gap are the same DOWN and the same one alert:
    #   V1 (check_vanished) a track lost in the middle of the picture within
    #      fall_vanish_down_secs of its head going below its hips;
    #   V2 (_found_down) a track whose first skeleton is already down (tipped,
    #      head at hip level or lower), born within fall_vanish_reborn_secs and
    #      reach of where another was lost in the middle of the picture.
    # On the night session's 46 mid-picture losses and four crowded clips they
    # marked exactly the three falls, nothing else.
    def _note_down(self, camera_id: str, track_id: int, st: _TrackState,
                   raw: PostureResult, pose: PoseEstimation, frame_w: int, frame_h: int) -> None:
        ts = pose.timestamp
        tipped = raw.torso_angle_deg >= settings.fall_torso_angle_deg
        if tipped and raw.hip_y > 0.0 and raw.head_y > raw.hip_y:
            st.down_at = ts
        if frame_w > 0 and frame_h > 0:
            pts = [(k.x, k.y) for k in pose.keypoints if k.confidence >= _MIN_KP_CONF]
            if pts:
                st.at_edge = (min(p[0] for p in pts) < _EDGE * frame_w
                              or max(p[0] for p in pts) > (1 - _EDGE) * frame_w
                              or min(p[1] for p in pts) < _EDGE * frame_h
                              or max(p[1] for p in pts) > (1 - _EDGE) * frame_h)
        if (st.born is None and tipped and raw.hip_y > 0.0
                and raw.head_y - raw.hip_y >= -settings.fall_vanish_reborn_head_frac
                * max(raw.body_ref_px, 1.0)):
            self._found_down(camera_id, track_id, st, raw, ts)

    def _found_down(self, camera_id: str, track_id: int, st: _TrackState,
                    raw: PostureResult, ts: datetime) -> None:
        """V2: this new track's first skeleton is already down where another
        was just lost in the middle of the picture — the person was on the
        floor through the gap. Its own alert, unless the lost one alerted."""
        for (cam, tid), other in self._state.items():
            if cam != camera_id or tid == track_id or other.at_edge or not other.last_hips:
                continue
            seen, x, y, ref = other.last_hips[-1]
            gone = (ts - seen).total_seconds()
            if not settings.fall_vanish_lost_secs <= gone <= settings.fall_vanish_reborn_secs:
                continue                       # still in view, or lost too long ago
            if math.hypot(x - raw.hip_x, y - raw.hip_y) > 3.0 * max(ref, raw.body_ref_px, 1.0):
                continue
            other.vanish_done = True
            last = self._last_fall.get((cam, tid))
            if last is not None and (ts - last).total_seconds() < settings.fall_cooldown_secs:
                return                         # its loss already alerted (V1)
            st.fall_alerted = True
            st.fall_drop = None
            st.fall_way = f"found down where track {tid} was lost"
            st.fall_confirmed_pending = True
            logger.warning("fall: camera=%s track=%s found down where track %s was lost "
                           "%.1f s before", camera_id, track_id, tid, gone)
            return

    def check_vanished(self, now: datetime) -> None:
        """V1: a track lost for fall_vanish_secs in the middle of the picture,
        whose head was below its hips within fall_vanish_down_secs of its last
        skeleton — marked for its one alert (confirm_fall drains it). Called
        by the fall rule every tick; each track is looked at once."""
        for (cam, tid), st in self._state.items():
            if st.vanish_done or not st.last_centroids:
                continue
            last = st.last_centroids[-1][0]
            if (now - last).total_seconds() < settings.fall_vanish_secs:
                continue
            st.vanish_done = True
            if (st.at_edge or st.down_at is None or st.fall_alerted
                    or (last - st.down_at).total_seconds() > settings.fall_vanish_down_secs):
                continue
            st.fall_alerted = True
            st.fall_drop = None
            st.fall_way = "lost from view with the head below the hips"
            st.fall_confirmed_pending = True
            logger.warning("fall: camera=%s track=%s lost from view with the head "
                           "below the hips", cam, tid)

    def _fall_cues(self, camera_id: str, track_id: int, st: _TrackState,
                   raw: PostureResult, ts: datetime) -> bool:
        """The ways into a fall besides a level body that came down (owner,
        2026-11-29: sensitivity first). Each is a run of skeletons that shows
        it, held for its own time and fall_confirmation_frames; while one has
        held, it is the same DOWN — the FALLEN label and one alert:

          (b) the head below the hips (fall_head_low_secs) — bending to the
              floor, kneeling head down, crawling — once seen upright lately;
          (c) the hips at floor height, below the person's own recent
              standing hip height at that spot (fall_floor_secs), not
              travelling — a slow collapse, a slide down a wall or off a
              chair, a fall along the camera's line of sight, sitting on the
              floor;
          (d) seated, the torso tipped to a fall angle (fall_slump_secs) —
              slumped onto a desk or a table, or sideways in a chair.

        A frame with no hips seen advances no run and ends none."""
        if raw.hip_y <= 0.0:
            return st.cue_down
        ref = max(raw.body_ref_px, 1.0)
        if (raw.hip_y - raw.head_y >= settings.fall_upright_head_frac * ref
                and raw.torso_angle_deg < (settings.fall_torso_angle_deg
                                           - settings.fall_angle_hysteresis_deg)):
            st.upright_at = ts
        # (b) the head below the hips
        low = raw.head_y > raw.hip_y and self._seen_upright(camera_id, track_id, st, raw, ts)
        st.head_low = _run(st.head_low, low, ts)
        # (c) the hips at floor height, where the person last stood — a
        # standing height taken before they last walked is from another spot:
        # walking toward a high camera lowers the hips in the picture, and a
        # sit-down there read as "a torso length lower" (bench replay 18:51)
        below = self._below_standing(st, raw)
        on_floor = (below is not None and below >= settings.fall_floor_drop
                    and st.stand_hip_at is not None
                    and (st.walked_at is None or st.stand_hip_at >= st.walked_at)
                    and (ts - st.stand_hip_at).total_seconds() <= settings.fall_floor_ref_secs)
        if not on_floor or (st.floor is not None and abs(raw.hip_x - st.floor_x) > 0.5 * ref):
            st.floor = None                    # off the floor, or travelling: start again
        if on_floor:
            if st.floor is None:
                st.floor_x = raw.hip_x
            st.floor = _run(st.floor, True, ts)
        # (d) seated, then slumped
        seated = (st.stable == Posture.SITTING or st.slump is not None
                  or (below is not None
                      and settings.fall_min_hip_drop <= below < settings.fall_floor_drop))
        st.slump = _run(st.slump, seated and raw.torso_angle_deg >= settings.fall_torso_angle_deg, ts)
        # (e) lying: the spine (hips to head) flat and the legs level with the
        # body — on a sofa, a bed or the floor, however slowly they got there
        # (owner, 2026-11-30: the sofa lie-downs read as sitting). Sitting, a
        # seated slump and a stoop all have the feet far below the hips. A
        # frame that does not show it ends nothing; a gap longer than
        # _LYING_GAP_SECS starts the run again.
        # (A level body like (a): off in the opt-in strict mode, where a level
        # body counts only when proven near the floor.)
        flat = (not settings.fall_require_near_floor
                and raw.head_seen and raw.legs_drop is not None
                and raw.legs_drop <= settings.fall_lying_legs_drop
                and (raw.shin_drop is None or raw.shin_drop <= settings.fall_lying_shin_drop)
                and math.degrees(math.atan2(abs(raw.head_x - raw.hip_x),
                                            raw.hip_y - raw.head_y))
                >= settings.fall_torso_angle_deg
                # a change seen happening: upright or seated lately, as in (b) —
                # someone found already lying (asleep in bed) is no new fall
                and self._seen_upright(camera_id, track_id, st, raw, ts))
        if flat:
            run = st.lying
            st.lying = ((ts, 1, ts) if run is None or (ts - run[2]).total_seconds() > _LYING_GAP_SECS
                        else (run[0], run[1] + 1, ts))
        st.cue_down = (_run_held(st.head_low, ts, settings.fall_head_low_secs)
                       or _run_held(st.floor, ts, settings.fall_floor_secs)
                       or _run_held(st.slump, ts, settings.fall_slump_secs)
                       or (flat and _run_held(st.lying, ts, settings.fall_lying_secs)))
        return st.cue_down

    @staticmethod
    def _cue_way(st: _TrackState, ts) -> str:
        """Which of the other ways in has held (the first that did)."""
        for run, secs, name in ((st.head_low, settings.fall_head_low_secs, "head below the hips"),
                                (st.floor, settings.fall_floor_secs, "hips at floor height"),
                                (st.slump, settings.fall_slump_secs, "seated, slumped"),
                                (st.lying, settings.fall_lying_secs, "lying, the legs level")):
            if _run_held(run, ts, secs):
                return name
        return "another way in"

    def fall_way(self, camera_id: str, track_id: int) -> str:
        """Which way into a fall raised this person's last alert — named in the
        FALL log line, so every alert says why it fired."""
        st = self._state.get((camera_id, track_id))
        return st.fall_way if st is not None else ""

    def _seen_upright(self, camera_id: str, track_id: int, st: _TrackState,
                      raw: PostureResult, ts: datetime) -> bool:
        """Seen upright (head well above the hips) within fall_upright_recent_
        secs — by this track, or, for a track younger than that (a fall is
        exactly when a tracker tends to swap ids), by a track of this camera
        last seen before it appeared, its hips within reach of this spot."""
        horizon = ts - timedelta(seconds=settings.fall_upright_recent_secs)
        if st.upright_at is not None and st.upright_at >= horizon:
            return True
        born = st.born or ts
        if born <= horizon:
            return False
        reach = 1.5 * max(raw.body_ref_px, 1.0)
        return any(cam == camera_id and tid != track_id and other.upright_at is not None
                   and other.upright_at >= horizon and other.last_hips
                   and other.last_hips[-1][0] < born
                   and abs(other.last_hips[-1][1] - raw.hip_x) <= reach
                   for (cam, tid), other in self._state.items())

    def _hip_drop(self, camera_id: str, track_id: int, st: _TrackState,
                  raw: PostureResult, ts: datetime) -> float:
        """How far the hips now sit below their highest point before the fall
        (frozen when the horizontal streak began — see _hip_peak), in torso
        lengths. A fall carries the hips to the ground; bending over or
        slumping onto a desk pivots about hips that stay put."""
        top, ref = st.fall_peak or self._hip_peak(camera_id, track_id, st, raw, ts)
        return (raw.hip_y - top) / max(ref, raw.body_ref_px, 1.0)

    @staticmethod
    def _landing(st: _TrackState, ts: datetime) -> bool:
        """The body is horizontal but has not landed: the hips dropped at least
        fall_landing_drop torso lengths over the last fall_landing_window_secs
        of the horizontal streak (frames before it are the fall itself)."""
        start = ts - timedelta(seconds=settings.fall_landing_window_secs)
        if st.fall_since is not None:
            start = max(start, st.fall_since)
        hips = [h for h in st.last_hips if h[0] >= start]
        if len(hips) < 2:
            return False
        return ((hips[-1][2] - hips[0][2]) / max(hips[-1][3], 1.0)
                >= settings.fall_landing_drop)

    @staticmethod
    def _below_standing(st: _TrackState, raw: PostureResult) -> float | None:
        """How far the hips now sit below where they were the last time this
        person stood, in torso lengths — or None when that reference cannot be
        trusted: never seen standing, or standing somewhere else in the room
        (more than two torso lengths away sideways, where perspective alone
        shifts the height). About 1.5 is the floor, under 1 a bed or a seat."""
        if st.stand_hip is None:
            return None
        x, y, ref = st.stand_hip
        ref = max(ref, 1.0)
        if abs(raw.hip_x - x) > 2.0 * ref:
            return None
        return (raw.hip_y - y) / ref

    def _hip_peak(self, camera_id: str, track_id: int, st: _TrackState,
                  raw: PostureResult, ts: datetime) -> tuple[float, float]:
        """(high hip y, torso px) over the last fall_descent_window_secs: the
        fall_hip_peak_quantile of the hip heights, not the single highest — one
        hip read a torso too high (a stooped body, half behind a desk, read
        twice differently: bench 2026-11-29, 258 vs 290 px a frame apart) is
        not where the hips were, and would turn a stoop into a "drop". A
        track younger than the window — a fall is exactly when a tracker tends
        to swap ids — also reads the tracks it may have replaced: this camera's
        tracks last seen before it appeared, with hips within reach of this
        spot. Someone still in view beside them is another person and never
        lends their height."""
        horizon = ts - timedelta(seconds=settings.fall_descent_window_secs)
        young = st.born is None or st.born > horizon
        born = st.born or ts
        reach = 1.5 * raw.body_ref_px
        ys, ref = [raw.hip_y], raw.body_ref_px
        for (cam, tid), other in self._state.items():
            if cam != camera_id or not other.last_hips:
                continue
            if tid != track_id and (not young or other.last_hips[-1][0] >= born):
                continue
            for t, x, y, r in other.last_hips:
                if t >= horizon and (tid == track_id or abs(x - raw.hip_x) <= reach):
                    ys.append(y)
                    ref = max(ref, r)
        ys.sort()
        return ys[int(settings.fall_hip_peak_quantile * (len(ys) - 1))], ref

    def _forget_stale(self, now: datetime) -> None:
        """Drop tracks unseen for STALE_SECS. Track ids only grow (hundreds a
        day per camera), so without this the per-track state lived as long as
        the process."""
        horizon = now - timedelta(seconds=self.STALE_SECS)
        for key in [k for k, st in self._state.items()
                    if not st.last_centroids or st.last_centroids[-1][0] < horizon]:
            self._state.pop(key, None)
            self._last_fall.pop(key, None)

    def seen(self, camera_id: str, track_id: int) -> bool:
        """A skeleton has been filed under this track (in the last STALE_SECS)."""
        return (camera_id, track_id) in self._state

    def posed_within(self, camera_id: str, track_id: int, now: datetime, secs: float) -> bool:
        """A skeleton has been filed under this track within `secs` of `now`."""
        st = self._state.get((camera_id, track_id))
        return bool(st is not None and st.last_centroids
                    and (now - st.last_centroids[-1][0]).total_seconds() <= secs)

    # Helpers for FallRule
    def fall_drop(self, camera_id: str, track_id: int) -> float | None:
        """How far below their standing hip height this person's hips were when
        their fall alerted (torso lengths): about 1.5 on the floor, under 1 on a
        bed or a sofa seat; None when that cannot be told."""
        st = self._state.get((camera_id, track_id))
        return st.fall_drop if st is not None else None

    def fall_deeper(self, camera_id: str, track_id: int) -> bool:
        """This person's latest alert is the SECOND of one fall episode: first
        read at furniture height, now at floor height. It is a new alert only
        when the first went out as "lying down" (a rest zone) — FallRule
        decides, as it alone knows how the first went out."""
        st = self._state.get((camera_id, track_id))
        return bool(st is not None and st.fall_deeper)

    def confirm_fall(self, camera_id: str, track_id: int) -> bool:
        """True once when the FSM confirms a fall and we're past cooldown."""
        key = (camera_id, track_id)
        st = self._state.get(key)
        if st is None or not st.fall_confirmed_pending:
            return False
        st.fall_confirmed_pending = False        # consume the one-shot
        now = clock.now()
        last = self._last_fall.get(key)
        # A fall from the bed to the floor is never held back by the cooldown
        # the lying-down before it started.
        if (last is not None and not st.fall_deeper
                and (now - last).total_seconds() < settings.fall_cooldown_secs):
            return False
        self._last_fall[key] = now
        return True

    def fall_alerted(self, camera_id: str, track_id: int) -> bool:
        """This person's fall (or lying down) has alerted and they have not got
        up since: FallRule's alert already reports that moment."""
        st = self._state.get((camera_id, track_id))
        return bool(st is not None and st.fall_alerted)
