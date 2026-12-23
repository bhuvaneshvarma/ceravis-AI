from __future__ import annotations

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
        self.last_seen = 0.0
        self.weak_born = False
        self.last_box = self.xyxy
        self.stood_h = 0.0

    @staticmethod
    def next_id() -> int:
        STrack._count += 1
        return STrack._count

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

    def predict(self) -> None:
        if self.mean is None:
            return
        mean = self.mean.copy()
        if self.state != TrackState.TRACKED:
            mean[6] = 0
            mean[7] = 0
        self.mean, self.covariance = self.shared_kalman.predict(mean, self.covariance)

    @staticmethod
    def multi_predict(stracks: list["STrack"]) -> None:
        for st in stracks:
            st.predict()

    def activate(self, frame_id: int) -> None:
        self.mean, self.covariance = self.shared_kalman.initiate(self._xywh)
        self._note_box(self.xyxy)
        self.tracklet_len = 0
        self.state = TrackState.TRACKED
        self.is_activated = frame_id == 1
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

    _STOOD_FADE = 0.995

    def _note_box(self, box) -> None:
        self.last_box = box
        self.stood_h = max(float(box[3] - box[1]), self.stood_h * self._STOOD_FADE)

    @property
    def down(self) -> bool:
        return float(self.last_box[3] - self.last_box[1]) < 0.6 * self.stood_h

    def mark_lost(self) -> None:
        self.state = TrackState.LOST

    def mark_removed(self) -> None:
        self.state = TrackState.REMOVED


def _join(a: list[STrack], b: list[STrack]) -> list[STrack]:
    seen = {t.track_id for t in a}
    return a + [t for t in b if t.track_id not in seen]


def _sub(a: list[STrack], b: list[STrack]) -> list[STrack]:
    ids = {t.track_id for t in b}
    return [t for t in a if t.track_id not in ids]


def _remove_duplicate(a: list[STrack], b: list[STrack]):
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
    __slots__ = ("box", "hits", "first", "seen")

    def __init__(self, box: STrack, now: float) -> None:
        self.box, self.hits, self.first, self.seen = box, 1, now, now

    def saw(self, box: STrack, now: float) -> "_Candidate":
        self.box, self.hits, self.seen = box, self.hits + 1, now
        return self


def _inside(box: STrack, others: list[STrack]) -> float:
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
        self.lost_secs = float(lost_secs)
        self.persist_frames = max(1, int(persist_frames))
        self._weak: list[_Candidate] = []
        self.down_reach = bool(down_reach)
        self.down_lost_secs = max(self.lost_secs, float(down_lost_secs or 0.0))

    def update(self, dets_xywh: np.ndarray, scores: np.ndarray,
               start_floor: float = 0.0) -> list[STrack]:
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

        unconfirmed = [t for t in self.tracked_stracks if not t.is_activated]
        tracked = [t for t in self.tracked_stracks if t.is_activated]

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

        dists = matching.iou_distance(unconfirmed, detections)
        matches, u_unconf, u_det = matching.linear_assignment(dists, 0.7)
        for it, idet in matches:
            unconfirmed[it].update(detections[idet], self.frame_id)
            activated.append(unconfirmed[it])
        for it in u_unconf:
            unconfirmed[it].mark_removed()
            removed.append(unconfirmed[it])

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

        for track in self.lost_stracks:
            wait = self.down_lost_secs if track.down else self.lost_secs
            if now - track.last_seen > wait:
                track.mark_removed()
                removed.append(track)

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

    _INSIDE = 0.5

    _DOWN_SIDE = 1.2
    _DOWN_NEAR = 0.7
    _DOWN_FAR = 0.25

    def _went_down(self, missing: list[STrack], dets: list[STrack],
                   people: list[STrack]) -> list[tuple[STrack, STrack]]:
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
                det.is_activated = True
                det.weak_born = True
                born.append(det)
            else:
                kept.append(c)
        taken = {i for i, _ in pairs}
        kept += [c for i, c in enumerate(cands) if i not in taken]
        self._weak = kept
        return born
