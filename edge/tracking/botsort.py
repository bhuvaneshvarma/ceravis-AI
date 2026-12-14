from __future__ import annotations

"""
Clean-room BoT-SORT multi-object tracker (torch-free).

This is a from-scratch implementation of the BoT-SORT algorithm — NOT a copy of
ultralytics' (AGPL) code — so it is safe to ship in a commercial product. It is
functionally equivalent:

  * Kalman filter on (cx, cy, w, h) — BoT-SORT's width/height state.
  * Two-stage ByteTrack association (high-score, then low-score) so weak/occluded
    detections still keep their IDs.
  * Lost-track buffer: a track that vanishes (full occlusion) is kept "lost" for
    `lost_secs` and re-associated by position when it reappears — so the
    original ID is restored once the occluder moves away.
  * Where a person went down (_went_down): a box no overlap could claim — the
    body changed shape, a standing box becoming a lying one — is still that
    person when it lies where they just stood and nobody else could own it.

Movement only: no appearance model (2.0 — everyone is "a person"; nothing is
recognised).

Camera-motion compensation (GMC) is intentionally omitted: the cameras are
static wall units, so GMC would only add per-frame optical-flow cost.
"""

from enum import IntEnum

import time

import numpy as np

from tracking.kalman_filter import KalmanFilterWH
from tracking import matching


class TrackState(IntEnum):
    NEW = 0
    TRACKED = 1
    LOST = 2
    REMOVED = 3


class STrack:
    """One tracklet. Detections are also wrapped as STracks for distance calc."""

    _count = 0
    shared_kalman = KalmanFilterWH()

    def __init__(self, xywh: np.ndarray, score: float) -> None:
        self._xywh = np.asarray(xywh, dtype=np.float32)
        self.score = float(score)

        self.mean: np.ndarray | None = None
        self.covariance: np.ndarray | None = None
        self.track_id = 0
        self.state = TrackState.NEW
        self.is_activated = False
        self.frame_id = 0
        self.start_frame = 0
        self.tracklet_len = 0
        self.last_seen = 0.0                 # monotonic time of the last match
        self.weak_born = False               # born from a weak box that held its place
        self.last_box = self.xyxy            # the box it was last matched to (xyxy)
        self.stood_h = 0.0                   # its recent tallest box height (_note_box)

    # ---- id ----------------------------------------------------------
    @staticmethod
    def next_id() -> int:
        STrack._count += 1
        return STrack._count

    # ---- geometry ----------------------------------------------------
    @property
    def xywh(self) -> np.ndarray:
        if self.mean is None:
            return self._xywh
        return self.mean[:4].copy()

    @property
    def xyxy(self) -> np.ndarray:
        cx, cy, w, h = self.xywh
        return np.array([cx - w / 2, cy - h / 2, cx + w / 2, cy + h / 2],
                        dtype=np.float32)

    # ---- kalman ------------------------------------------------------
    def predict(self) -> None:
        if self.mean is None:
            return
        mean = self.mean.copy()
        if self.state != TrackState.TRACKED:
            mean[6] = 0     # freeze width velocity while lost
            mean[7] = 0     # freeze height velocity while lost
        self.mean, self.covariance = self.shared_kalman.predict(mean, self.covariance)

    @staticmethod
    def multi_predict(stracks: list["STrack"]) -> None:
        for st in stracks:
            st.predict()

    # ---- lifecycle ---------------------------------------------------
    def activate(self, frame_id: int) -> None:
        self.mean, self.covariance = self.shared_kalman.initiate(self._xywh)
        self._note_box(self.xyxy)
        self.tracklet_len = 0
        self.state = TrackState.TRACKED
        self.is_activated = frame_id == 1       # first frame activates immediately
        self.track_id = self.next_id()
        self.frame_id = frame_id
        self.start_frame = frame_id
        self.last_seen = time.monotonic()

    def re_activate(self, det: "STrack", frame_id: int, new_id: bool = False) -> None:
        self.mean, self.covariance = self.shared_kalman.update(
            self.mean, self.covariance, det._xywh)
        self.tracklet_len = 0
        self.state = TrackState.TRACKED
        self.is_activated = True
        self.frame_id = frame_id
        self.last_seen = time.monotonic()
        self.score = det.score
        self._note_box(det.xyxy)
        if new_id:
            self.track_id = self.next_id()

    def went_down(self, det: "STrack", frame_id: int) -> None:
        """The same person in a new shape (BoTSORT._went_down): the motion
        state starts again from this box — the standing box's size and speed
        say nothing about a body lying on the floor — and the id stays."""
        self.mean, self.covariance = self.shared_kalman.initiate(det._xywh)
        self.tracklet_len = 0
        self.state = TrackState.TRACKED
        self.is_activated = True
        self.frame_id = frame_id
        self.last_seen = time.monotonic()
        self.score = det.score
        self._note_box(det.xyxy)

    def update(self, det: "STrack", frame_id: int) -> None:
        self.frame_id = frame_id
        self.last_seen = time.monotonic()
        self.tracklet_len += 1
        self.mean, self.covariance = self.shared_kalman.update(
            self.mean, self.covariance, det._xywh)
        self.state = TrackState.TRACKED
        self.is_activated = True
        self.score = det.score
        self._note_box(det.xyxy)

    # The tallest recent box fades this much a match (10 a second: about
    # half in 13 s), so a person who sat down long ago stands at their seat.
    _STOOD_FADE = 0.995

    def _note_box(self, box) -> None:
        self.last_box = box
        self.stood_h = max(float(box[3] - box[1]), self.stood_h * self._STOOD_FADE)

    @property
    def down(self) -> bool:
        """Last seen with a box well under its recent standing height: on the
        way down, or on the floor."""
        return float(self.last_box[3] - self.last_box[1]) < 0.6 * self.stood_h

    def mark_lost(self) -> None:
        self.state = TrackState.LOST

    def mark_removed(self) -> None:
        self.state = TrackState.REMOVED


# ---------------------------------------------------------------------
def _join(a: list[STrack], b: list[STrack]) -> list[STrack]:
    seen = {t.track_id for t in a}
    return a + [t for t in b if t.track_id not in seen]


def _sub(a: list[STrack], b: list[STrack]) -> list[STrack]:
    ids = {t.track_id for t in b}
    return [t for t in a if t.track_id not in ids]


def _remove_duplicate(a: list[STrack], b: list[STrack]):
    """Drop near-identical tracks (IoU>0.85) keeping the longer-lived one."""
    if not a or not b:
        return a, b
    pdist = matching.iou_distance(a, b)
    pairs = np.where(pdist < 0.15)
    dupa, dupb = set(), set()
    for p, q in zip(*pairs):
        timep = a[p].frame_id - a[p].start_frame
        timeq = b[q].frame_id - b[q].start_frame
        if timep > timeq:
            dupb.add(q)
        else:
            dupa.add(p)
    resa = [t for i, t in enumerate(a) if i not in dupa]
    resb = [t for i, t in enumerate(b) if i not in dupb]
    return resa, resb


class _Candidate:
    """A weak box followed frame to frame: its latest box, how many frames it
    was seen in, and when it was first and last seen (monotonic seconds)."""

    __slots__ = ("box", "hits", "first", "seen")

    def __init__(self, box: STrack, now: float) -> None:
        self.box, self.hits, self.first, self.seen = box, 1, now, now

    def saw(self, box: STrack, now: float) -> "_Candidate":
        self.box, self.hits, self.seen = box, self.hits + 1, now
        return self


def _inside(box: STrack, others: list[STrack]) -> float:
    """The largest share of `box`'s area that lies inside one of `others`."""
    if not others:
        return 0.0
    x1, y1, x2, y2 = box.xyxy
    area = max((x2 - x1) * (y2 - y1), 1e-6)
    best = 0.0
    for o in others:
        ox1, oy1, ox2, oy2 = o.xyxy
        w = min(x2, ox2) - max(x1, ox1)
        h = min(y2, oy2) - max(y1, oy1)
        if w > 0 and h > 0:
            best = max(best, w * h / area)
    return best


class BoTSORT:
    """One tracker instance per camera."""

    def __init__(self, *, track_high_thresh: float, track_low_thresh: float,
                 new_track_thresh: float, match_thresh: float,
                 lost_secs: float = 2.0, persist_frames: int = 5,
                 down_reach: bool = True, down_lost_secs: float | None = None) -> None:
        self.track_high_thresh = track_high_thresh
        self.track_low_thresh = track_low_thresh
        self.new_track_thresh = new_track_thresh
        self.match_thresh = match_thresh

        self.tracked_stracks: list[STrack] = []
        self.lost_stracks: list[STrack] = []
        self.removed_stracks: list[STrack] = []
        self.frame_id = 0
        # A lost track expires after this much WALL time (see
        # settings.tracker_lost_secs) — the same at any detection rate.
        self.lost_secs = float(lost_secs)
        # Weak boxes (below new_track_thresh) that no track took, followed
        # frame to frame (_Candidate). One that holds its place starts a track:
        # a person first seen lying (see _persistent).
        self.persist_frames = max(1, int(persist_frames))
        self._weak: list[_Candidate] = []
        self.down_reach = bool(down_reach)        # stage 3 (_went_down) on
        # A person lost while DOWN (STrack.down — their box well under their
        # standing height: falling, or on the floor) is waited for this long
        # at that spot instead: the detector often sees nobody lying low for
        # several seconds, and they must come back as themselves, never as a
        # new person found "standing" as they get up.
        self.down_lost_secs = max(self.lost_secs, float(down_lost_secs or 0.0))

    def update(self, dets_xywh: np.ndarray, scores: np.ndarray,
               start_floor: float = 0.0) -> list[STrack]:
        """
        dets_xywh: (N, 4) [cx, cy, w, h]; scores: (N,).
        start_floor: a box scoring below it may only CONTINUE a person already
        tracked (the low stage, _went_down) — it never starts or grows a track
        of its own. The detection runner passes the camera's person bar, so a
        box the detector is unsure of (a body mid-fall, lying, half hidden)
        keeps its person's id, and a chair or a coat never becomes one.
        Returns the currently active tracks.
        """
        self.frame_id += 1
        activated: list[STrack] = []
        refind: list[STrack] = []
        lost: list[STrack] = []
        removed: list[STrack] = []

        scores = np.asarray(scores, dtype=np.float32)
        remain_high = scores >= self.track_high_thresh
        inds_low = (scores > self.track_low_thresh) & (~remain_high)

        def make(mask) -> list[STrack]:
            out = []
            idxs = np.where(mask)[0]
            for i in idxs:
                out.append(STrack(dets_xywh[i], scores[i]))
            return out

        detections = make(remain_high)
        detections_low = make(inds_low)

        # Split current tracks into confirmed vs not-yet-confirmed.
        unconfirmed = [t for t in self.tracked_stracks if not t.is_activated]
        tracked = [t for t in self.tracked_stracks if t.is_activated]

        # ---- stage 1: high-score dets vs (tracked + lost), IoU ----
        strack_pool = _join(tracked, self.lost_stracks)
        STrack.multi_predict(strack_pool)
        dists = matching.iou_distance(strack_pool, detections)
        matches, u_track, u_det = matching.linear_assignment(dists, self.match_thresh)
        for it, idet in matches:
            track, det = strack_pool[it], detections[idet]
            if track.state == TrackState.TRACKED:
                track.update(det, self.frame_id)
                activated.append(track)
            else:
                track.re_activate(det, self.frame_id, new_id=False)
                refind.append(track)

        # ---- stage 2: low-score dets vs remaining TRACKED tracks, IoU only ----
        r_tracked = [strack_pool[i] for i in u_track
                     if strack_pool[i].state == TrackState.TRACKED]
        dists = matching.iou_distance(r_tracked, detections_low)
        matches, u_track2, u_low = matching.linear_assignment(dists, 0.5)
        for it, idet in matches:
            track, det = r_tracked[it], detections_low[idet]
            if track.state == TrackState.TRACKED:
                track.update(det, self.frame_id)
                activated.append(track)
            else:
                track.re_activate(det, self.frame_id, new_id=False)
                refind.append(track)
        for it in u_track2:
            track = r_tracked[it]
            if track.state != TrackState.LOST:
                track.mark_lost()
                lost.append(track)

        # ---- stage 3: a body gone down where a person just stood ----
        detections = [detections[i] for i in u_det]
        detections_low = [detections_low[i] for i in u_low]
        if self.down_reach:
            taken = {id(t) for t in activated + refind}
            missing = [t for t in strack_pool if id(t) not in taken]
            for track, det in self._went_down(missing, detections + detections_low,
                                              activated + refind):
                if track in lost:
                    lost.remove(track)
                track.went_down(det, self.frame_id)
                (refind if track in self.lost_stracks else activated).append(track)
                detections = [d for d in detections if d is not det]
                detections_low = [d for d in detections_low if d is not det]

        # ---- unconfirmed tracks (single-detection) vs remaining high dets ----
        dists = matching.iou_distance(unconfirmed, detections)
        matches, u_unconf, u_det = matching.linear_assignment(dists, 0.7)
        for it, idet in matches:
            unconfirmed[it].update(detections[idet], self.frame_id)
            activated.append(unconfirmed[it])
        for it in u_unconf:
            unconfirmed[it].mark_removed()
            removed.append(unconfirmed[it])

        # ---- init new tracks from strong leftover detections ----
        weak = [d for d in detections_low if d.score >= start_floor]
        for idet in u_det:
            det = detections[idet]
            if det.score < self.new_track_thresh:
                weak.append(det)
                continue
            det.activate(self.frame_id)
            activated.append(det)
        now = time.monotonic()
        activated.extend(self._persistent(
            weak, [t for t in strack_pool + activated if t.state != TrackState.REMOVED],
            now))

        # ---- expire lost tracks past their time ----
        for track in self.lost_stracks:
            wait = self.down_lost_secs if track.down else self.lost_secs
            if now - track.last_seen > wait:
                track.mark_removed()
                removed.append(track)

        # ---- bookkeeping ----
        self.tracked_stracks = [t for t in self.tracked_stracks
                                if t.state == TrackState.TRACKED]
        self.tracked_stracks = _join(self.tracked_stracks, activated)
        self.tracked_stracks = _join(self.tracked_stracks, refind)
        self.lost_stracks = _sub(self.lost_stracks, self.tracked_stracks)
        self.lost_stracks.extend(lost)
        self.lost_stracks = _sub(self.lost_stracks, removed)
        self.tracked_stracks, self.lost_stracks = _remove_duplicate(
            self.tracked_stracks, self.lost_stracks)
        self.removed_stracks.extend(removed)
        if len(self.removed_stracks) > 1000:
            self.removed_stracks = self.removed_stracks[-1000:]

        return [t for t in self.tracked_stracks if t.is_activated]

    _INSIDE = 0.5        # share of a weak box inside a tracked person's box

    # Where a body can land, from the box a person was last seen standing in
    # (height H, feet at its bottom centre): its centre within _DOWN_SIDE H of
    # the feet sideways; its bottom no higher than half-way up the standing
    # box and at most _DOWN_NEAR H below the feet (falling toward a high
    # camera moves the body down the picture); its top at most _DOWN_FAR H
    # above the standing head (falling away from it); no taller than the
    # person stood.
    _DOWN_SIDE = 1.2
    _DOWN_NEAR = 0.7
    _DOWN_FAR = 0.25

    def _went_down(self, missing: list[STrack], dets: list[STrack],
                   people: list[STrack]) -> list[tuple[STrack, STrack]]:
        """(track, box) pairs: a person whose box no overlap could claim this
        frame, and the one box lying where their body can land (_DOWN_*).

        A quick fall turns a tall box into a wide, low one in a frame or two;
        their overlap falls under what the first stage needs (IoU 0.2), so the
        person was lost and a new id began — already lying, with no history:
        no standing height, no descent, and the posture read afresh (owner,
        2026-12-14: "it takes him as a new person, standing"). Only an
        unambiguous pair is joined: the box the only one in that person's
        reach, the person the only one whose reach holds it, and the box not
        mostly inside someone already matched (a carer bending over them)."""
        if not missing or not dets:
            return []
        reach: dict[int, list[int]] = {}
        owners: dict[int, list[int]] = {}
        for i, t in enumerate(missing):
            x1, y1, x2, y2 = t.last_box
            h = max(y2 - y1, 1.0)
            foot = (x1 + x2) / 2.0
            for j, d in enumerate(dets):
                dx1, dy1, dx2, dy2 = d.xyxy
                if (abs((dx1 + dx2) / 2.0 - foot) <= self._DOWN_SIDE * h
                        and y1 + 0.5 * h <= dy2 <= y2 + self._DOWN_NEAR * h
                        and dy1 >= y1 - self._DOWN_FAR * h
                        and dy2 - dy1 <= h
                        and _inside(d, people) < self._INSIDE):
                    reach.setdefault(i, []).append(j)
                    owners.setdefault(j, []).append(i)
        return [(missing[i], dets[js[0]]) for i, js in reach.items()
                if len(js) == 1 and len(owners[js[0]]) == 1]

    def _persistent(self, weak: list[STrack], people: list[STrack],
                    now: float) -> list[STrack]:
        """Weak boxes no track took, followed frame to frame by overlap (IoU >=
        0.5). One seen persist_frames times over at least lost_secs starts a
        track at once, marked weak_born (see Track.weak_born).

        lost_secs because that is how long a LOST track waits to be re-found: a
        person missed for a moment whose next boxes are weak is re-found by their
        OWN track when a strong box returns, never replaced by a new one (at 5
        frames, replay showed six seated people split across 20 track ids). A
        candidate survives a gap of up to lost_secs, so a box flickering about
        the threshold still counts; one that moves (no overlap) starts again.

        A box mostly inside a person already tracked or lost (`people`) is part
        of that person — the upper body of someone seated behind a desk — and
        never counts: as a second track it took that person's skeleton."""
        weak = [w for w in weak if _inside(w, people) < self._INSIDE]
        cands = [c for c in self._weak if now - c.seen <= self.lost_secs
                 and _inside(c.box, people) < self._INSIDE]
        pairs = []
        if cands and weak:
            cost = matching.iou_distance([c.box for c in cands], weak)
            pairs, _, _ = matching.linear_assignment(cost, 0.5)
        cand_of = {j: i for i, j in pairs}
        kept: list[_Candidate] = []
        born: list[STrack] = []
        for j, det in enumerate(weak):
            i = cand_of.get(j)
            c = _Candidate(det, now) if i is None else cands[i].saw(det, now)
            if c.hits >= self.persist_frames and now - c.first >= self.lost_secs:
                det.activate(self.frame_id)
                det.is_activated = True      # it has already held its place
                det.weak_born = True
                born.append(det)
            else:
                kept.append(c)
        taken = {i for i, _ in pairs}
        kept += [c for i, c in enumerate(cands) if i not in taken]   # missed now
        self._weak = kept
        return born
