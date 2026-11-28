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
        if new_id:
            self.track_id = self.next_id()

    def update(self, det: "STrack", frame_id: int) -> None:
        self.frame_id = frame_id
        self.last_seen = time.monotonic()
        self.tracklet_len += 1
        self.mean, self.covariance = self.shared_kalman.update(
            self.mean, self.covariance, det._xywh)
        self.state = TrackState.TRACKED
        self.is_activated = True
        self.score = det.score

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
                 lost_secs: float = 2.0, persist_frames: int = 5) -> None:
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

    def update(self, dets_xywh: np.ndarray, scores: np.ndarray) -> list[STrack]:
        """
        dets_xywh: (N, 4) [cx, cy, w, h]; scores: (N,).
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

        # ---- unconfirmed tracks (single-detection) vs remaining high dets ----
        detections = [detections[i] for i in u_det]
        dists = matching.iou_distance(unconfirmed, detections)
        matches, u_unconf, u_det = matching.linear_assignment(dists, 0.7)
        for it, idet in matches:
            unconfirmed[it].update(detections[idet], self.frame_id)
            activated.append(unconfirmed[it])
        for it in u_unconf:
            unconfirmed[it].mark_removed()
            removed.append(unconfirmed[it])

        # ---- init new tracks from strong leftover detections ----
        weak = [detections_low[i] for i in u_low]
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
            if now - track.last_seen > self.lost_secs:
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
