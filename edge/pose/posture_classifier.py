from __future__ import annotations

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


NOSE = 0
LEFT_EYE, RIGHT_EYE = 1, 2
LEFT_EAR, RIGHT_EAR = 3, 4
LEFT_SHOULDER, RIGHT_SHOULDER = 5, 6
LEFT_HIP, RIGHT_HIP = 11, 12
LEFT_KNEE, RIGHT_KNEE = 13, 14
LEFT_ANKLE, RIGHT_ANKLE = 15, 16

_MIN_KP_CONF = 0.20
_EDGE = 0.03


class Posture(str, Enum):
    STANDING = "standing"
    SITTING = "sitting"
    WALKING = "walking"
    FALLEN = "fallen"
    UNKNOWN = "unknown"


@dataclass(slots=True, frozen=True)
class PostureResult:
    posture: Posture
    confidence: float
    torso_angle_deg: float
    avg_knee_angle_deg: float
    centroid_xy: tuple[float, float]
    body_ref_px: float = 1.0
    head_y: float = 0.0
    head_x: float = 0.0
    legs_visible: bool = True
    truncated_bottom: bool = False
    span_px: float = 1.0
    hip_x: float = 0.0
    hip_y: float = 0.0
    head_seen: bool = True
    legs_drop: float | None = None
    shin_drop: float | None = None


def _avg_point(pts: list[tuple[float, float, float]]) -> tuple[float, float, float] | None:
    xs, ys, cs = [], [], []
    for x, y, c in pts:
        if c >= _MIN_KP_CONF:
            xs.append(x); ys.append(y); cs.append(c)
    if not xs:
        return None
    return sum(xs) / len(xs), sum(ys) / len(ys), sum(cs) / len(cs)


def _angle_deg(a: tuple[float, float], b: tuple[float, float],
               c: tuple[float, float]) -> float:
    bax, bay = a[0] - b[0], a[1] - b[1]
    bcx, bcy = c[0] - b[0], c[1] - b[1]
    dot = bax * bcx + bay * bcy
    nA = math.hypot(bax, bay); nC = math.hypot(bcx, bcy)
    if nA == 0 or nC == 0:
        return 0.0
    cos = max(-1.0, min(1.0, dot / (nA * nC)))
    return math.degrees(math.acos(cos))


def _torso_angle(kps, shoulder, hip, span: float) -> float:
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
        vy = -vy
    return math.degrees(math.atan2(abs(vx), vy))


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

    head = _avg_point([kps[NOSE], kps[LEFT_EYE], kps[RIGHT_EYE],
                       kps[LEFT_EAR], kps[RIGHT_EAR]])
    head_y = head[1] if head is not None else sy
    head_x = head[0] if head is not None else sx

    xs = [k.x for k in pose.keypoints if k.confidence >= _MIN_KP_CONF]
    ys = [k.y for k in pose.keypoints if k.confidence >= _MIN_KP_CONF]
    centroid = (sum(xs) / len(xs), sum(ys) / len(ys)) if xs else (0.0, 0.0)

    body_ref = math.hypot(sx - hx, sy - hy)
    if body_ref < 1.0:
        body_ref = (max(ys) - min(ys)) if ys else 1.0
    body_ref = max(body_ref, 1.0)
    legs = [kps[i][1] for i in (LEFT_KNEE, RIGHT_KNEE, LEFT_ANKLE, RIGHT_ANKLE)
            if kps[i][2] > _MIN_KP_CONF]
    legs_drop = (max(legs) - hy) / body_ref if legs else None
    shins = [(kps[a][1] - kps[k][1]) / body_ref
             for k, a in ((LEFT_KNEE, LEFT_ANKLE), (RIGHT_KNEE, RIGHT_ANKLE))
             if kps[k][2] > _MIN_KP_CONF and kps[a][2] > _MIN_KP_CONF]
    shin_drop = max(shins) if shins else None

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

    def _leg_ratio(h, k, a):
        if min(kps[h][2], kps[k][2], kps[a][2]) <= _MIN_KP_CONF:
            return None
        shin = math.hypot(kps[a][0] - kps[k][0], kps[a][1] - kps[k][1])
        return math.hypot(kps[k][0] - kps[h][0], kps[k][1] - kps[h][1]) / max(shin, 1.0)
    ratios = [r for r in (_leg_ratio(LEFT_HIP, LEFT_KNEE, LEFT_ANKLE),
                          _leg_ratio(RIGHT_HIP, RIGHT_KNEE, RIGHT_ANKLE)) if r is not None]
    thigh_shin = sum(ratios) / len(ratios) if ratios else None

    fall_thr = settings.fall_torso_angle_deg

    if torso_ang >= fall_thr:
        return PostureResult(Posture.FALLEN, 0.85, torso_ang, knee_ang,
                             centroid, body_ref, head_y, head_x,
                             legs_visible=bool(present), span_px=span, hip_x=hx, hip_y=hy,
                             head_seen=head is not None, legs_drop=legs_drop,
                             shin_drop=shin_drop)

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
    return (streak >= frames and since is not None
            and (ts - since).total_seconds() >= secs)


def _run(run: tuple | None, on: bool, ts) -> tuple | None:
    if not on:
        return None
    if run is None or (ts - run[2]).total_seconds() > settings.fall_hold_secs:
        return (ts, 1, ts)
    return (run[0], run[1] + 1, ts)


_LYING_GAP_SECS = 0.6


def _run_held(run: tuple | None, ts, secs: float) -> bool:
    return run is not None and _held(run[1], run[0], ts,
                                     settings.fall_confirmation_frames, secs)


@dataclass(slots=True)
class _TrackState:
    last_postures: deque
    last_centroids: deque
    last_heads: deque
    last_hips: deque
    fall_streak: int = 0
    walk_streak: int = 0
    stable: Posture = Posture.UNKNOWN
    sit_stand_streak: int = 0
    commit_base: Posture = Posture.UNKNOWN
    commit_streak: int = 0
    occluded_streak: int = 0
    fall_since: datetime | None = None
    walk_since: datetime | None = None
    sit_stand_since: datetime | None = None
    commit_since: datetime | None = None
    occluded_since: datetime | None = None
    still_anchor: tuple | None = None
    still_since: datetime | None = None
    move_streak: int = 0
    move_since: datetime | None = None
    soft: bool = False
    fall_down: bool = False
    fall_alerted: bool = False
    fall_confirmed_pending: bool = False
    fall_last: datetime | None = None
    fall_peak: tuple | None = None
    fall_drop: float | None = None
    fall_deeper: bool = False
    fall_way: str = ""
    stand_hip: tuple | None = None
    stand_hip_at: datetime | None = None
    walked_at: datetime | None = None
    born: datetime | None = None
    upright_at: datetime | None = None
    head_low: tuple | None = None
    floor: tuple | None = None
    slump: tuple | None = None
    lying: tuple | None = None
    floor_x: float = 0.0
    cue_down: bool = False
    down_at: datetime | None = None
    at_edge: bool = False
    vanish_done: bool = False
    upright: deque = field(default_factory=lambda: deque(maxlen=96))
    own_sit_since: datetime | None = None
    seat_ref: tuple | None = None
    own_stand_since: datetime | None = None


class PostureTracker:
    HISTORY = 64
    HIP_HISTORY = 64
    STALE_SECS = 60.0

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
        frame_h: int = 0,
        frame_w: int = 0,
    ) -> PostureResult:
        self._updates += 1
        if self._updates % 512 == 0:
            self._forget_stale(pose.timestamp)
        st = self._state[(camera_id, track_id)]
        raw = classify_frame(pose, frame_h)
        self._note_down(camera_id, track_id, st, raw, pose, frame_w, frame_h)

        st.last_postures.append(raw.posture)
        st.last_centroids.append((pose.timestamp, *raw.centroid_xy, raw.body_ref_px))
        if raw.head_y > 0.0:
            st.last_heads.append((pose.timestamp, raw.head_y,
                                  raw.body_ref_px, raw.span_px))
        if st.born is None:
            st.born = pose.timestamp
        if raw.hip_y > 0.0:
            st.last_hips.append((pose.timestamp, raw.hip_x, raw.hip_y, raw.body_ref_px))

        self._update_fall_fsm(camera_id, track_id, st, raw, pose.timestamp)

        def out(posture: Posture) -> PostureResult:
            return PostureResult(posture, raw.confidence, raw.torso_angle_deg,
                                 raw.avg_knee_angle_deg, raw.centroid_xy,
                                 raw.body_ref_px, raw.head_y, raw.head_x)

        if st.fall_down or st.cue_down:
            st.stable = Posture.FALLEN
            return out(Posture.FALLEN)

        ts = pose.timestamp
        before = st.stable
        base = raw.posture if raw.posture in (Posture.STANDING, Posture.SITTING) else None
        if base is not None:
            st.still_anchor = None
            if st.stable in (Posture.UNKNOWN, Posture.FALLEN) or st.soft:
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
            want = self._hidden_posture(st, raw, ts)
            if want is not None:
                st.stable = want
                st.soft = True
        elif (raw.legs_visible is False and not raw.truncated_bottom
                and st.stable in (Posture.STANDING, Posture.SITTING)):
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
                    st.soft = False
            else:
                st.occluded_streak = 0
        else:
            st.sit_stand_streak = 0
            st.occluded_streak = 0

        if st.stable == Posture.STANDING and self._own_sit(st, raw, ts):
            st.stable, st.soft = Posture.SITTING, False
            st.sit_stand_streak = st.occluded_streak = 0
        if (st.stable == Posture.SITTING and before != Posture.SITTING
                and self._travelling_across(st, raw)):
            st.stable = before
            st.sit_stand_streak = st.occluded_streak = 0
        if st.stable == Posture.SITTING:
            if before != Posture.SITTING and st.seat_ref is None and len(st.upright) >= 3:
                st.seat_ref = self._own_ref(st)
            if self._own_stand(st, raw, ts):
                st.stable, st.soft = Posture.STANDING, False
                st.sit_stand_streak = st.occluded_streak = 0
        if st.stable != Posture.SITTING:
            st.seat_ref, st.own_stand_since = None, None

        stable = (st.stable if st.stable != Posture.UNKNOWN
                  else Posture.UNKNOWN if raw.posture == Posture.FALLEN else raw.posture)

        if (stable == Posture.STANDING and raw.posture == Posture.STANDING
                and raw.hip_y > 0.0):
            st.stand_hip = (raw.hip_x, raw.hip_y, raw.body_ref_px)
            st.stand_hip_at = ts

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

    _OWN_SIT_SIDE = 1.0
    _OWN_SIT_GROW = 1.1

    def _own_sit(self, st: _TrackState, raw: PostureResult, ts) -> bool:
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
        st.upright.clear()
        return True

    def _own_stand(self, st: _TrackState, raw: PostureResult, ts) -> bool:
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
        top = sorted(st.upright, key=lambda s: s[1])[:max(3, len(st.upright) // 5)]
        mid = lambda i: statistics.median(s[i] for s in top)   # noqa: E731
        return mid(1), mid(2), mid(3), mid(4)

    def _hidden_posture(self, st: _TrackState, raw: PostureResult, ts) -> Posture | None:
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
        x, y = (raw.hip_x, raw.hip_y) if raw.hip_y > 0.0 else raw.centroid_xy
        a = st.still_anchor
        if (a is None or math.hypot(x - a[0], y - a[1])
                > settings.posture_hidden_sit_max_move * max(raw.body_ref_px, 1.0)):
            st.still_anchor, st.still_since = (x, y), ts
            return False
        return (ts - st.still_since).total_seconds() >= settings.posture_hidden_sit_secs

    @staticmethod
    def _window_start(hist: deque, secs: float | None = None):
        t_new = hist[-1][0]
        span = settings.walking_motion_window_secs if secs is None else secs
        return next(x for x in hist if (t_new - x[0]).total_seconds() <= span)

    def _is_moving(self, st: _TrackState, raw: PostureResult) -> bool:
        if len(st.last_centroids) < 2:
            return False
        t_old, x_old, y_old, _ = self._window_start(st.last_centroids)
        t_new, x_new, y_new, _ = st.last_centroids[-1]
        dt = max((t_new - t_old).total_seconds(), 1e-3)
        disp = math.hypot(x_new - x_old, y_new - y_old)
        speed_frac = (disp / dt) / max(raw.body_ref_px, 1.0)
        return (speed_frac >= settings.walking_motion_body_fraction
                and disp >= settings.walking_min_pixels)

    def _travelling_across(self, st: _TrackState, raw: PostureResult) -> bool:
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
        if len(st.last_heads) < 2:
            return False
        t_old, y_old, _, _ = self._window_start(st.last_heads)
        t_new, y_new, ref_new, _ = st.last_heads[-1]
        if (t_new - t_old).total_seconds() <= 0:
            return False
        dy_frac = (y_new - y_old) / max(ref_new, 1.0)
        thr = settings.posture_transition_head_frac
        if from_posture == Posture.SITTING and to_posture == Posture.STANDING:
            return dy_frac <= -thr
        if from_posture == Posture.STANDING and to_posture == Posture.SITTING:
            return dy_frac >= thr
        return False

    def _scale_ratio(self, st: _TrackState) -> float:
        if len(st.last_heads) < 2:
            return 1.0
        span_old = self._window_start(st.last_heads)[3]
        span_new = st.last_heads[-1][3]
        return (span_new / span_old) if span_old > 1.0 else 1.0

    def _receding(self, st: _TrackState) -> bool:
        return self._scale_ratio(st) < (1.0 - settings.posture_recede_shrink_frac)

    def _occluded_transition(self, st: _TrackState,
                             raw: PostureResult) -> Posture | None:
        if len(st.last_heads) < 2:
            return None
        t_old, y_old, _, _ = self._window_start(st.last_heads)
        t_new, y_new, ref_new, _ = st.last_heads[-1]
        if (t_new - t_old).total_seconds() <= 0:
            return None
        if raw.torso_angle_deg >= settings.fall_torso_angle_deg:
            return None
        dy_frac = (y_new - y_old) / max(ref_new, 1.0)
        thr = settings.posture_occluded_sit_head_frac
        scale = self._scale_ratio(st)
        recede = settings.posture_recede_shrink_frac
        hip = settings.posture_occluded_hip_frac
        hip_dy = self._hip_shift(st)
        if (dy_frac >= thr and scale >= (1.0 - recede)
                and (hip_dy is None or hip_dy >= hip)):
            return Posture.SITTING
        if (dy_frac <= -thr and scale <= (1.0 + recede)
                and (hip_dy is None or hip_dy <= -hip)):
            return Posture.STANDING
        return None

    def _hip_travel(self, st: _TrackState) -> float:
        if len(st.last_hips) < 3:
            return 0.0
        half = settings.walking_motion_window_secs / 2.0
        _ta, xa, ya, _ = self._window_start(st.last_hips)
        _tm, xm, ym, _ = self._window_start(st.last_hips, half)
        _tb, xb, yb, ref = st.last_hips[-1]
        ref = max(ref, 1.0)
        return min(math.hypot(xm - xa, ym - ya), math.hypot(xb - xm, yb - ym)) / ref

    def _hip_shift(self, st: _TrackState) -> float | None:
        if len(st.last_hips) < 2:
            return None
        t_old, _x0, y_old, _r0 = self._window_start(st.last_hips)
        t_new, _x1, y_new, ref = st.last_hips[-1]
        if (t_new - t_old).total_seconds() <= 0:
            return None
        return (y_new - y_old) / max(ref, 1.0)

    def _update_fall_fsm(self, camera_id: str, track_id: int, st: _TrackState,
                         raw: PostureResult, ts: datetime) -> None:
        no_torso = raw.hip_y <= 0.0
        if raw.posture == Posture.FALLEN:
            if st.fall_streak == 0:
                st.fall_since = ts
                st.fall_peak = self._hip_peak(camera_id, track_id, st, raw, ts)
            st.fall_streak += 1
            st.fall_last = ts
        elif no_torso or raw.torso_angle_deg >= (settings.fall_torso_angle_deg
                                                 - settings.fall_angle_hysteresis_deg):
            if (st.fall_streak and not st.fall_down and st.fall_last is not None
                    and (ts - st.fall_last).total_seconds() > settings.fall_hold_secs):
                st.fall_streak, st.fall_peak = 0, None
        else:
            st.fall_streak, st.fall_peak = 0, None
            st.fall_down = False
        if (_held(st.fall_streak, st.fall_since, ts, settings.fall_confirmation_frames,
                  settings.fall_confirm_secs) and not st.fall_down and not no_torso):
            need = settings.fall_min_hip_drop
            st.fall_down = need <= 0 or self._hip_drop(camera_id, track_id, st, raw, ts) >= need
        cue = self._fall_cues(camera_id, track_id, st, raw, ts)
        if no_torso:
            return

        if st.fall_down or cue:
            below = self._below_standing(st, raw)
            deeper = (st.fall_alerted and st.fall_drop is not None and below is not None
                      and st.fall_drop < settings.rest_lying_max_drop <= below)
            if not st.fall_alerted or deeper:
                st.fall_alerted = True
                st.fall_drop = below if deeper or not self._landing(st, ts) else None
                st.fall_deeper = deeper
                st.fall_way = ("level body, hips came down" if st.fall_down
                               else self._cue_way(st, ts))
                st.fall_confirmed_pending = True
        else:
            st.fall_alerted = False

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
        for (cam, tid), other in self._state.items():
            if cam != camera_id or tid == track_id or other.at_edge or not other.last_hips:
                continue
            seen, x, y, ref = other.last_hips[-1]
            gone = (ts - seen).total_seconds()
            if not settings.fall_vanish_lost_secs <= gone <= settings.fall_vanish_reborn_secs:
                continue
            if math.hypot(x - raw.hip_x, y - raw.hip_y) > 3.0 * max(ref, raw.body_ref_px, 1.0):
                continue
            other.vanish_done = True
            last = self._last_fall.get((cam, tid))
            if last is not None and (ts - last).total_seconds() < settings.fall_cooldown_secs:
                return
            st.fall_alerted = True
            st.fall_drop = None
            st.fall_way = f"found down where track {tid} was lost"
            st.fall_confirmed_pending = True
            logger.warning("fall: camera=%s track=%s found down where track %s was lost "
                           "%.1f s before", camera_id, track_id, tid, gone)
            return

    def check_vanished(self, now: datetime) -> None:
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
        if raw.hip_y <= 0.0:
            return st.cue_down
        ref = max(raw.body_ref_px, 1.0)
        if (raw.hip_y - raw.head_y >= settings.fall_upright_head_frac * ref
                and raw.torso_angle_deg < (settings.fall_torso_angle_deg
                                           - settings.fall_angle_hysteresis_deg)):
            st.upright_at = ts
        low = raw.head_y > raw.hip_y and self._seen_upright(camera_id, track_id, st, raw, ts)
        st.head_low = _run(st.head_low, low, ts)
        below = self._below_standing(st, raw)
        on_floor = (below is not None and below >= settings.fall_floor_drop
                    and st.stand_hip_at is not None
                    and (st.walked_at is None or st.stand_hip_at >= st.walked_at)
                    and (ts - st.stand_hip_at).total_seconds() <= settings.fall_floor_ref_secs)
        if not on_floor or (st.floor is not None and abs(raw.hip_x - st.floor_x) > 0.5 * ref):
            st.floor = None
        if on_floor:
            if st.floor is None:
                st.floor_x = raw.hip_x
            st.floor = _run(st.floor, True, ts)
        seated = (st.stable == Posture.SITTING or st.slump is not None
                  or (below is not None
                      and settings.fall_min_hip_drop <= below < settings.fall_floor_drop))
        st.slump = _run(st.slump, seated and raw.torso_angle_deg >= settings.fall_torso_angle_deg, ts)
        flat = (raw.head_seen and raw.legs_drop is not None
                and raw.legs_drop <= settings.fall_lying_legs_drop
                and (raw.shin_drop is None or raw.shin_drop <= settings.fall_lying_shin_drop)
                and math.degrees(math.atan2(abs(raw.head_x - raw.hip_x),
                                            raw.hip_y - raw.head_y))
                >= settings.fall_torso_angle_deg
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
        for run, secs, name in ((st.head_low, settings.fall_head_low_secs, "head below the hips"),
                                (st.floor, settings.fall_floor_secs, "hips at floor height"),
                                (st.slump, settings.fall_slump_secs, "seated, slumped"),
                                (st.lying, settings.fall_lying_secs, "lying, the legs level")):
            if _run_held(run, ts, secs):
                return name
        return "another way in"

    def fall_way(self, camera_id: str, track_id: int) -> str:
        st = self._state.get((camera_id, track_id))
        return st.fall_way if st is not None else ""

    def _seen_upright(self, camera_id: str, track_id: int, st: _TrackState,
                      raw: PostureResult, ts: datetime) -> bool:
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
        top, ref = st.fall_peak or self._hip_peak(camera_id, track_id, st, raw, ts)
        return (raw.hip_y - top) / max(ref, raw.body_ref_px, 1.0)

    @staticmethod
    def _landing(st: _TrackState, ts: datetime) -> bool:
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
        if st.stand_hip is None:
            return None
        x, y, ref = st.stand_hip
        ref = max(ref, 1.0)
        if abs(raw.hip_x - x) > 2.0 * ref:
            return None
        return (raw.hip_y - y) / ref

    def _hip_peak(self, camera_id: str, track_id: int, st: _TrackState,
                  raw: PostureResult, ts: datetime) -> tuple[float, float]:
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
        horizon = now - timedelta(seconds=self.STALE_SECS)
        for key in [k for k, st in self._state.items()
                    if not st.last_centroids or st.last_centroids[-1][0] < horizon]:
            self._state.pop(key, None)
            self._last_fall.pop(key, None)

    def seen(self, camera_id: str, track_id: int) -> bool:
        return (camera_id, track_id) in self._state

    def posed_within(self, camera_id: str, track_id: int, now: datetime, secs: float) -> bool:
        st = self._state.get((camera_id, track_id))
        return bool(st is not None and st.last_centroids
                    and (now - st.last_centroids[-1][0]).total_seconds() <= secs)

    def fall_drop(self, camera_id: str, track_id: int) -> float | None:
        st = self._state.get((camera_id, track_id))
        return st.fall_drop if st is not None else None

    def fall_deeper(self, camera_id: str, track_id: int) -> bool:
        st = self._state.get((camera_id, track_id))
        return bool(st is not None and st.fall_deeper)

    def confirm_fall(self, camera_id: str, track_id: int) -> bool:
        key = (camera_id, track_id)
        st = self._state.get(key)
        if st is None or not st.fall_confirmed_pending:
            return False
        st.fall_confirmed_pending = False
        now = clock.now()
        last = self._last_fall.get(key)
        if (last is not None and not st.fall_deeper
                and (now - last).total_seconds() < settings.fall_cooldown_secs):
            return False
        self._last_fall[key] = now
        return True

    def fall_alerted(self, camera_id: str, track_id: int) -> bool:
        st = self._state.get((camera_id, track_id))
        return bool(st is not None and st.fall_alerted)
