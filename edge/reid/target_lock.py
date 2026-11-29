from __future__ import annotations

"""
Target lock manager — the policy layer on top of the tracker.

The tracker (BoT-SORT) gives appearance-stable IDs. This decides WHICH of those
IDs is the enrolled recipient and keeps that decision through trouble:

  acquire   : no target yet -> hybrid-match EVERY track's feature against the
              gallery, lock the clear winner.
  verify    : target visible & not occluded -> re-confirm with the gallery;
              refresh the lock; allow adaptive capture.
  freeze    : another person overlaps the target (occlusion) -> HOLD the lock,
              do NOT update identity, do NOT capture adaptive (so the intruder
              can't poison the gallery) until they separate.
  release   : target visible, not occluded, but mismatches N times -> drop the
              lock at once (don't ride the TTL on the wrong person).
  reacquire : target track vanished (full occlusion) -> when a track reappears
              near the last known spot AND matches appearance, re-lock and the
              recipient keeps following — original identity restored.

Colour cameras only. An infrared camera recognises nobody (owner,
2026-11-29): the runner never asks this manager about one, so every bar here is
the one in settings.

Face evidence (reid/face_identity.py) is folded into the same decisions
where settings.face_enabled, and it comes FIRST. It is judged on the track's usable looks of the last few seconds, never
on one glance: several looks that all say "someone else" veto a candidate and
release a lock; several that say "the recipient" CONFIRM — which takes a new
lock whatever the clothes (the body bar and the clothes-based recency /
bystander vetoes do not apply; only another enrolled person's body can
contradict it), keeps a lock through body drift, and lets the new outfit be
learned. No usable face = the body rules, unchanged. Bars from a joint
body+face test on the bench — see settings.face_*.

It is deliberately tracker-agnostic and side-effect-free: `update()` returns a
plan; the caller applies it to the registry / identity buffer / adaptive queue.
"""

import time
from dataclasses import dataclass, field

from config.settings import settings


def _iou(a, b) -> float:
    ax1, ay1, ax2, ay2 = a
    bx1, by1, bx2, by2 = b
    ix1, iy1 = max(ax1, bx1), max(ay1, by1)
    ix2, iy2 = min(ax2, bx2), min(ay2, by2)
    iw, ih = max(0.0, ix2 - ix1), max(0.0, iy2 - iy1)
    inter = iw * ih
    ua = (ax2 - ax1) * (ay2 - ay1) + (bx2 - bx1) * (by2 - by1) - inter
    return inter / ua if ua > 0 else 0.0


def _center(b) -> tuple[float, float]:
    return (b[0] + b[2]) / 2.0, (b[1] + b[3]) / 2.0


@dataclass(slots=True)
class _CamState:
    recipient_id: str | None = None
    track_id: int | None = None
    last_cx: float = 0.0
    last_cy: float = 0.0
    last_w: float = 1.0
    last_score: float = 0.0
    mismatch_streak: int = 0
    lost_since: float = 0.0              # monotonic when the track went missing; 0 = present
    was_frozen: bool = False            # last tick froze on a neighbour (huddle) — re-verify on exit


@dataclass(slots=True)
class LockOutcome:
    target_track_id: int | None = None
    recipient_id: str | None = None
    # track_id -> (recipient_id|None, is_target, score, view_label)
    identities: dict = field(default_factory=dict)
    adaptive: tuple | None = None        # (track_id, recipient_id, score) or None
    recency: float | None = None         # recency score behind an acquire/reacquire
    released: bool = False               # lock was dropped this tick (confirmed mismatch)
    release_reason: str = ""             # why — logged by the runner
    # The target is locked but NOT confirmed on this camera this tick (its track
    # is gone and no confident reacquire here). The caller widens the search —
    # drops the per-camera registry focus so EVERY camera is scanned to re-find
    # them next door — without forgetting who the recipient is.
    lost: bool = False
    # The target's own face confirmed them this tick (verify, or a face-first
    # acquire): `adaptive` may be learned even below reid_adaptive_min_score —
    # their body looks different today, and the face vouches for it.
    face_confirmed: bool = False


class TargetLockManager:
    def __init__(self, gallery, recency=None, memory=None) -> None:
        self._gallery = gallery
        # Short-term appearance memory of the confirmed target. Used ONLY on the
        # acquire / reacquire paths — steady-state verification stays on the
        # gallery, so a drifting recent memory can never quietly redefine who the
        # recipient is. See reid/recency_buffer.py.
        self._recency = recency
        # Auto-harvested pool of confirmed NON-recipients (reid/track_memory.py).
        # A re-find candidate that looks more like a known bystander than like the
        # recipient is vetoed — this is what stops the "same-score other person"
        # from inheriting the lock. Optional: None simply disables the veto.
        self._memory = memory
        self._state: dict[str, _CamState] = {}
        # (camera, track_id) -> monotonic time its face last said "not the
        # recipient". Such a track is locked again only on a CONFIRMING face.
        self._face_no: dict[tuple[str, int], float] = {}

    def forget(self, camera_id: str) -> None:
        self._state.pop(camera_id, None)

    def update(self, camera_id: str, boxes: dict[int, tuple],
               feat_for, face_for=None,
               elsewhere: frozenset = frozenset()) -> LockOutcome:
        """
        boxes:    track_id -> (x1, y1, x2, y2)
        feat_for: track_id -> smooth feature (np.ndarray) or None
        face_for: (track_id, recipient_id) -> (face score, face width px) or
                  None — the track's latest face look against that recipient's
                  enrolled faces. None disables face evidence entirely.
        elsewhere: recipients locked on ANOTHER camera right now. One person
                  is in one room: here they can be found only by their own
                  face, never by a body that merely looks like them.
        """
        self._face_for = face_for
        self._elsewhere = elsewhere
        st = self._state.setdefault(camera_id, _CamState())
        out = LockOutcome()
        if not boxes:
            return out

        occluded = self._occlusion(boxes)

        # ---- have a locked target whose track is still alive --------------
        if st.recipient_id is not None and st.track_id in boxes:
            tid = st.track_id
            box = boxes[tid]
            st.lost_since = 0.0
            # FREEZE when another person is OCCLUDING or merely NEAR the target:
            # a padded crop then contains their pixels, so verifying / learning /
            # pushing recency off it would file the neighbour under the recipient.
            # Hold the lock on BoT-SORT's own appearance-fused association and
            # resume the instant they separate — no foreign pixels, ever.
            near = (settings.target_proximity_freeze
                    and not self._alone(boxes, tid))
            if near or occluded.get(tid, 0.0) >= settings.target_occlusion_iou:
                st.was_frozen = True           # a huddle can swap ids under us
                self._remember(st, box)
                self._emit(out, st, tid, st.last_score)
                return out

            # Just came OUT of a freeze — the neighbour separated. BoT-SORT may
            # have handed our target's id to that other person during the huddle.
            # Before trusting the held id, re-pick the recipient among the now-
            # clean, separated tracks by their PRE-huddle appearance (recency,
            # frozen through the huddle) fused with the gallery, and move the lock
            # to the winner if the id was swapped. This is the one clean-frame
            # ReID check the swap needs — no new capture path, recency already
            # holds the last confident looks.
            if st.was_frozen:
                st.was_frozen = False
                cand = self._best_match(boxes, feat_for, want=st.recipient_id,
                                        spatial_from=st, acquire=False,
                                        camera_id=camera_id)
                if cand is not None and cand[0] in boxes and cand[0] != tid:
                    tid = st.track_id = cand[0]
                    box = boxes[tid]
                    st.mismatch_streak = 0

            feat = feat_for(tid)
            if feat is None:                       # no fresh look this tick; hold
                self._emit(out, st, tid, st.last_score)
                return out

            m = self._gallery.match(feat)
            face = self._face_verdict(tid, st.recipient_id)
            if face == "veto":
                # A clear face that is NOT the recipient: the strongest possible
                # contradiction. Release now instead of riding out the mismatch
                # count on the wrong person.
                self._face_no[(camera_id, tid)] = time.monotonic()
                st.recipient_id = None
                st.track_id = None
                st.mismatch_streak = 0
                out.released, out.release_reason = True, "face veto"
                return out
            if m.recipient_id == st.recipient_id and (m.is_match or face == "confirm"):
                st.mismatch_streak = 0
                st.last_score = m.score
                self._remember(st, box)
                self._emit(out, st, tid, m.score, m.view_label)
                # Learn only when a readable face does not disagree: a weak or
                # not-yet-read face on a locked track is exactly how a stranger
                # in the recipient's colours taught the gallery (2026-09-24).
                if self._alone(boxes, tid) and face not in ("weak", "pending"):
                    out.adaptive = (tid, st.recipient_id, m.score)
                    out.face_confirmed = face == "confirm"
                return out

            # mismatch while clearly visible -> count toward release
            st.mismatch_streak += 1
            if st.mismatch_streak >= settings.target_mismatch_release_checks:
                st.recipient_id = None
                st.track_id = None
                st.mismatch_streak = 0
                out.released = True
                out.release_reason = (f"body mismatch x{settings.target_mismatch_release_checks}"
                                      f" (last {m.score:.2f})")
                return out
            self._emit(out, st, tid, m.score)     # tentatively hold one more tick
            return out

        # ---- locked recipient but its track vanished -> reacquire ----------
        if st.recipient_id is not None:
            cand = self._best_match(boxes, feat_for, want=st.recipient_id,
                                    spatial_from=st, acquire=False,
                                    camera_id=camera_id)
            if cand is not None:
                tid, score, view, box = cand
                out.recency = self._last_recency
                st.track_id = tid
                st.mismatch_streak = 0
                st.last_score = score
                st.lost_since = 0.0
                self._remember(st, box)
                self._emit(out, st, tid, score, view)
                if (occluded.get(tid, 0.0) < settings.target_occlusion_iou
                        and self._alone(boxes, tid)):
                    out.adaptive = (tid, st.recipient_id, score)
                    out.face_confirmed = self._last_face_first
                return out
            # Not on this camera this tick. Widen the search (drop the registry
            # focus so every camera is scanned) but KEEP who the recipient is for
            # the fast same-camera reacquire — until it has been too long, when we
            # forget the per-camera memory so a later look-alike near the old spot
            # cannot inherit the lock and a clean gallery acquire takes over.
            now = time.monotonic()
            if st.lost_since == 0.0:
                st.lost_since = now
            out.lost = True
            if now - st.lost_since > settings.target_reacquire_ttl_secs:
                self._state.pop(camera_id, None)
            return out

        # ---- no target yet -> acquire the clearest match ------------------
        cand = self._best_match(boxes, feat_for, want=None, spatial_from=None,
                                acquire=True, camera_id=camera_id)
        if cand is not None:
            tid, score, view, box = cand
            rid = self._last_match_rid
            out.recency = self._last_recency
            st.recipient_id = rid
            st.track_id = tid
            st.mismatch_streak = 0
            st.last_score = score
            self._remember(st, box)
            self._emit(out, st, tid, score, view)
            if (occluded.get(tid, 0.0) < settings.target_occlusion_iou
                    and self._alone(boxes, tid)):
                out.adaptive = (tid, rid, score)
                out.face_confirmed = self._last_face_first
        return out

    # ---- helpers -----------------------------------------------------
    _last_match_rid: str | None = None
    _last_recency: float | None = None
    _last_face_first: bool = False         # the last pick was made by the face
    _elsewhere: frozenset = frozenset()    # recipients locked on another camera

    @staticmethod
    def _emit(out: LockOutcome, st: _CamState, tid: int, score: float,
              view=None) -> None:
        """Publish `tid` as the target this tick."""
        out.target_track_id = tid
        out.recipient_id = st.recipient_id
        out.identities[tid] = (st.recipient_id, True, score, view)

    _face_for = None

    def _face_verdict(self, tid: int, recipient_id: str | None) -> str | None:
        return self._face_eval(tid, recipient_id)[0]

    def _face_eval(self, tid: int, recipient_id: str | None):
        """(verdict, best score) from the track's usable face looks of the last
        face_max_age_secs — where settings.face_enabled. Verdicts:
          'pending' not looked at yet (a new lock waits for the look);
          'veto'    >= face_veto_min_looks usable looks, ALL below the veto bar;
          'confirm' >= face_confirm_min_looks looks at or above the confirm bar;
          'weak'    a readable face that does not vouch (best < acquire bar);
          None      no usable face / nothing decisive either way.
        One glance never decides: a turned or small face is not a usable look
        (reid/face_identity.py), and a verdict needs several."""
        if self._face_for is None or not recipient_id or not settings.face_enabled:
            return None, None
        f = self._face_for(tid, recipient_id)
        if f is None:
            return "pending", None
        best, n, n_pass = f
        if best is None or not n:
            return None, None
        if n >= settings.face_veto_min_looks and best < settings.face_veto_score:
            return "veto", best
        if n_pass >= settings.face_confirm_min_looks:
            return "confirm", best
        return ("weak" if best < settings.face_acquire_score else None), best

    def _best_match(self, boxes, feat_for, want, spatial_from, acquire=False,
                    camera_id=None):
        """Return (track_id, score, view, box) of the best match, or None — the
        PREMIUM re-find, precision over recall by design.

        `want` restricts to one recipient; `spatial_from` adds a distance gate;
        `acquire` demands a stronger score for taking a brand-new lock.

        The score is the gallery score FUSED with short-term recency whenever a
        live memory exists (see _fuse) — so a candidate that clears the general
        gallery bar but looks nothing like the target's last few seconds is
        vetoed. On top of that, a candidate that looks more like a KNOWN
        bystander than like the recipient is vetoed by the negative pool. And the
        winner must beat the runner-up TRACK by a clear margin: two people who
        both look like the recipient lock NOBODY — we keep searching rather than
        gamble on which one is real. Steady-state verification above stays on the
        gallery alone; all of this applies only to acquire / reacquire.

        FACE FIRST: a candidate whose own face CONFIRMS the recipient (several
        usable looks) is taken ahead of every body match, whatever they wear —
        clothes are exactly what the body score and the recency / bystander
        vetoes measure, so none of those apply to it. Two face-confirmed
        candidates lock nobody."""
        self._last_match_rid = None
        self._last_recency = None
        self._last_face_first = False
        scored = []  # (fused_score, tid, view, box, recipient_id, recency, face)
        faced = []   # face-confirmed: (face best, tid, view, box, recipient_id)
        for tid, box in boxes.items():
            feat = feat_for(tid)
            if feat is None:
                continue
            m = self._gallery.match(feat)
            rid = want if want is not None else m.recipient_id
            if m.is_match and m.recipient_id != rid:
                continue                      # the body is ANOTHER enrolled person
            face, fbest = self._face_eval(tid, rid)
            key = (camera_id, tid)
            if face == "veto":
                self._face_no[key] = time.monotonic()
                continue                      # their face says someone else
            said_no = self._face_no.get(key)
            if said_no is not None:
                if time.monotonic() - said_no > settings.face_veto_hold_secs:
                    self._face_no.pop(key, None)
                elif face != "confirm":
                    continue                  # only the face may undo its own "no"
            if rid in self._elsewhere and face != "confirm":
                continue                      # they are locked in another room
            if spatial_from is not None and not self._within(spatial_from, box):
                continue
            if face == "confirm":
                faced.append((fbest, tid, m.view_label, box, rid))
                continue
            if not m.is_match:
                continue
            if acquire and face == "weak":
                continue                      # a readable face must vouch for a NEW lock
            score, rec = self._fuse(m.recipient_id, m.score, feat)
            if score is None:
                continue                      # recency veto — see _fuse
            if self._memory is not None:
                neg = self._memory.negative_score(feat)
                if (neg >= settings.reid_negative_veto_score
                        and neg - score >= settings.reid_negative_veto_margin):
                    continue                  # looks more like a known non-target
                # Cross-camera boost: does this candidate also match the
                # recipient's OWN recent exit from another room? If so, lift it
                # above a gallery look-alike. Boost only — never lowers the bar.
                if camera_id is not None:
                    cont = self._memory.target_continuation(
                        camera_id, feat, m.recipient_id)
                    if (cont is not None and cont >= settings.track_memory_min_score
                            and cont > score):
                        w = settings.reid_continuation_weight
                        score = (1.0 - w) * score + w * cont
            scored.append((score, tid, m.view_label, box, m.recipient_id, rec, face))
        if faced:
            if len(faced) > 1:
                return None                   # two faces say "recipient" — pick nobody
            fbest, tid, view, box, rid = faced[0]
            self._last_match_rid = rid
            self._last_face_first = True
            return (tid, fbest, view, box)
        if not scored:
            return None
        scored.sort(key=lambda t: t[0], reverse=True)
        best = scored[0]
        if (len(scored) > 1
                and best[0] - scored[1][0] < settings.reid_target_pick_margin):
            return None                       # a look-alike ties the winner — pick nobody
        bar = settings.reid_acquire_min_score
        if acquire and best[0] < bar:
            return None                       # not confident enough for a NEW lock
        if acquire and best[6] == "pending":
            # Body alone never takes a NEW lock before the face had its look
            # (≤ one ReID tick): a stranger in the recipient's colours scored
            # 0.80 on the body and was locked for a second until the face
            # released it (bench, 2026-09-24). No face in view still locks.
            return None
        self._last_match_rid = best[4]
        self._last_recency = best[5]
        return (best[1], best[0], best[2], best[3])

    def _fuse(self, rid, gallery_score: float, feat):
        """(fused_score, recency_score), or (None, recency) when recency VETOES.

        With NO live memory — cold start, or the target has been gone longer than
        reid_recency_ttl_secs — the gallery score stands unchanged. That fallback
        is deliberate and load-bearing: recency must never be able to block the
        very first lock, which is exactly when no memory can exist yet."""
        if self._recency is None or not rid:
            return gallery_score, None
        rec = self._recency.score(rid, feat)
        if rec is None:
            return gallery_score, None        # no memory — gallery alone
        if rec < settings.reid_recency_min_score:
            return None, rec                  # nothing like the last sighting
        w = settings.reid_recency_weight
        return (1.0 - w) * gallery_score + w * rec, rec

    @staticmethod
    def _alone(boxes: dict[int, tuple], tid: int) -> bool:
        """Is this track far enough from EVERY other person to learn from safely?

        Adaptive capture used to be gated on the occlusion threshold — actual
        box overlap (IoU >= target_occlusion_iou). That is far too late. Long
        before two boxes overlap, a neighbour is already inside the target's
        crop: crop_person pads by crop_padding_frac, so someone merely STANDING
        NEAR contributes their pixels to the vector we are about to file under
        the recipient's name.

        The failure that causes is self-reinforcing and hard to see. A
        contaminated vector enters the gallery, which raises the neighbour's
        match score, which makes them a better candidate next time, which
        captures more of them. The gallery drifts onto the wrong person one
        confident sample at a time, and every score involved looks healthy
        throughout.

        So learning requires SOLITUDE, not merely non-overlap: no other track's
        centre within reid_adaptive_solitude_frac box-widths."""
        me = boxes.get(tid)
        if me is None:
            return False
        mx, my = _center(me)
        span = max(1.0, me[2] - me[0])
        limit = settings.reid_adaptive_solitude_frac * span
        for other, box in boxes.items():
            if other == tid:
                continue
            ox, oy = _center(box)
            if ((mx - ox) ** 2 + (my - oy) ** 2) ** 0.5 <= limit:
                return False
        return True

    @staticmethod
    def _occlusion(boxes: dict[int, tuple]) -> dict[int, float]:
        ids = list(boxes)
        occ = {t: 0.0 for t in ids}
        for i in range(len(ids)):
            for j in range(i + 1, len(ids)):
                v = _iou(boxes[ids[i]], boxes[ids[j]])
                occ[ids[i]] = max(occ[ids[i]], v)
                occ[ids[j]] = max(occ[ids[j]], v)
        return occ

    @staticmethod
    def _remember(st: _CamState, box) -> None:
        cx, cy = _center(box)
        st.last_cx, st.last_cy = cx, cy
        st.last_w = max(box[2] - box[0], 1.0)

    @staticmethod
    def _within(st: _CamState, box) -> bool:
        cx, cy = _center(box)
        dist = ((cx - st.last_cx) ** 2 + (cy - st.last_cy) ** 2) ** 0.5
        return dist <= settings.target_reacquire_max_dist_frac * st.last_w
