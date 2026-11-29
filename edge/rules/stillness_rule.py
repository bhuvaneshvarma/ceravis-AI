from __future__ import annotations

"""
Long-dwell welfare checks on the care recipient (CR) — and, on an infrared
camera, on everyone.

Each is a repeating **75-minute slot**: WINDOW minutes quiet, then one snapshot
per minute for the next COUNT minutes, then the slot resets and repeats.

  • NO MOTION — the CR's **whole skeleton is frozen**: not one pose keypoint has
    moved for the full window. The serious case (possible collapse /
    unconsciousness): a CRITICAL `no_motion` alert fires at the window mark, then
    a `no_motion_snapshot` every minute to the end of the slot.
  • NO TRANSITION — the CR is still moving/active but hasn't changed posture
    (e.g. sitting on the couch knitting for hours) for the window. Snapshot-only
    `no_transition_snapshot` burst; NO alert. Suppressed while NO MOTION is active,
    so a frozen person only raises the emergency, not the routine check.

NIGHT: an infrared camera recognises nobody (owner, 2026-11-29), so the CR is
never found there. Instead every person an infrared camera sees runs the same
two checks on their own clock — a frozen body alerts whoever it is
(Event.anyone) — with no transition narrated only while exactly one person is
seen on infrared (with several, whose posture held cannot be told apart).

Definitions:
  - "motion" = the verdict of rules/target_motion.py — a fixed-ROI pixel
    signature (primary, sensitive) fused with a conservative pose-keypoint
    channel, behind M-of-N hysteresis. That module owns the whole signal and
    documents why the previous max-over-keypoints statistic made no_motion
    unreachable: it called 72.9% of ticks "motion" on a motionless person.

    This is what makes NO MOTION mean *the body is genuinely immobile* while
    still detecting the minute movements that keep a seated, active person out
    of it: a person knitting keeps resetting the clock with their hands, which
    the pixel channel sees at a 2.3x margin over sensor noise.
  - "transition" = the posture LABEL (sitting/standing/walking) changing.
"""

import uuid
from datetime import datetime

from common import clock
from config.settings import settings
from ingestion import illumination
from pose.posture_classifier import Posture
from rules.target_motion import TargetMotionDetector
from schemas.event import Event
from rules.rule_context import RuleContext


# postures that count as a "held" state for the no-transition check
_HELD = (Posture.SITTING, Posture.STANDING)



class _Burst:
    """One snapshot-per-minute burst counter (up to COUNT)."""

    def __init__(self) -> None:
        self.n = 0
        self.last: datetime | None = None

    def reset(self) -> None:
        self.n = 0
        self.last = None

    def done(self) -> bool:
        return self.n >= settings.stillness_burst_count

    def due(self, now: datetime) -> bool:
        if self.done():
            return False
        if self.last is not None and \
                (now - self.last).total_seconds() < settings.stillness_burst_interval_secs:
            return False
        self.n += 1
        self.last = now
        return True


class _Person:
    """One person's two clocks and the motion detector that runs one of them.
    ONE owner of "is this person moving" — pixels + pose, fused (see
    rules/target_motion.py for why the old max-over-keypoints statistic made
    no_motion unreachable)."""

    def __init__(self) -> None:
        self.motion = TargetMotionDetector()
        self.still: float = 0.0                       # secs frozen, from the detector
        self.posture: Posture | None = None
        self.posture_since: datetime | None = None    # held since
        self.nm = _Burst()                            # no-motion burst
        self.nt = _Burst()                            # no-transition burst
        self.verdict = None

    def track_posture(self, posture: Posture, now: datetime) -> None:
        if posture != self.posture:
            self.posture = posture
            self.posture_since = now
            self.nt.reset()

    def posture_held(self, now: datetime) -> float:
        return (now - self.posture_since).total_seconds() if self.posture_since else 0.0

    def restart_motion_and_posture(self, now: datetime) -> None:
        self.motion.reset()           # restart the frozen clock at zero
        self.still = 0.0
        self.posture_since = now

    def restart_posture(self, now: datetime) -> None:
        self.posture_since = now

    def reset(self) -> None:
        self.motion.reset()
        self.still = 0.0
        self.posture = None
        self.posture_since = None
        self.nm.reset()
        self.nt.reset()


class StillnessRule:
    FRESH_SECS = 5.0     # ignore stale per-camera track results (idle cameras)

    def __init__(self) -> None:
        self._cr = _Person()                         # the care recipient
        # (camera_id, track_id) -> the clocks of a person on an INFRARED
        # camera. Pruned every tick against who is seen there.
        self._dark: dict[tuple[str, int], _Person] = {}
        self.last_verdict = None                     # observability (/ai/stillness)

    @property
    def _motion_still(self) -> float:
        """Seconds the care recipient has been frozen (/ai/stillness)."""
        return self._cr.still

    def evaluate(self, ctx: RuleContext) -> list[Event]:
        now = clock.now()
        events: list[Event] = []
        s = ctx.find_recipient(now, self.FRESH_SECS)
        if s is None:
            self._cr.reset()
        else:
            events += self._check(self._cr, ctx, s.camera_id, s.track, s.keypoints,
                                  s.posture, now, rid=s.identity.recipient_id)
            self.last_verdict = self._cr.verdict
        return events + self._infrared(ctx, now)

    def _infrared(self, ctx: RuleContext, now: datetime) -> list[Event]:
        """Everyone on an infrared camera, each on their own clock."""
        people = [(cam, t) for cam, res in ctx.fresh_tracks(now, self.FRESH_SECS).items()
                  if illumination.is_ir(cam) for t in res.tracks]
        alone = len(people) == 1
        events: list[Event] = []
        seen: set[tuple[str, int]] = set()
        for cam, t in people:
            key = (cam, t.track_id)
            seen.add(key)
            p = self._dark.get(key)
            if p is None:
                p = self._dark[key] = _Person()
            rec = ctx.postures.get(cam, t.track_id)
            events += self._check(p, ctx, cam, t, ctx.keypoints(cam, t.track_id),
                                  rec.posture if rec is not None else Posture.UNKNOWN,
                                  now, anyone=True, transitions=alone)
        for key in [k for k in self._dark if k not in seen]:
            del self._dark[key]
        return events

    def _check(self, p: _Person, ctx: RuleContext, cam: str, track, kps,
               posture: Posture, now: datetime, *, rid: str | None = None,
               anyone: bool = False, transitions: bool = True) -> list[Event]:
        """One person's two checks this tick."""
        frame = None
        if ctx.frames is not None:
            fd = ctx.frames.get(cam)
            frame = fd.frame if fd is not None else None

        p.verdict = p.motion.update(cam, kps, track.bbox, frame, now,
                                    scene_epoch=illumination.epoch(cam))
        if p.verdict.moving:
            p.nm.reset()
        p.still = p.verdict.still_secs
        p.track_posture(posture, now)

        window = settings.stillness_window_secs
        posture_hold = p.posture_held(now)
        tid = track.track_id

        # NO MOTION (frozen) takes priority — it's the emergency. Completing the
        # slot restarts BOTH timers so a still-frozen person keeps raising
        # no_motion, never falling through to no_transition.
        if p.still >= window:
            return self._burst(p.nm, now, cam, tid, rid, p.restart_motion_and_posture,
                               held=p.still, anyone=anyone)
        # else NO TRANSITION (active/moving but posture unchanged)
        if transitions and posture_hold >= window and posture in _HELD:
            return self._burst(p.nt, now, cam, tid, rid, p.restart_posture,
                               held=posture_hold, posture=posture, anyone=anyone)
        return []

    # ---- burst emission ---------------------------------------------
    @staticmethod
    def _burst(burst: _Burst, now, cam, tid, rid, on_done, *, held: float,
               posture: Posture | None = None, anyone: bool = False) -> list[Event]:
        """One event per due minute. `held` = how long the condition has lasted
        (it rides on the event, so the text reads 'for 1 h 2 min'); `posture` is
        given for NO TRANSITION only — no posture means NO MOTION."""
        events: list[Event] = []
        if burst.due(now):
            if posture is None:
                # first snapshot of the slot is the CRITICAL alert; rest are snaps
                etype = "no_motion" if burst.n == 1 else "no_motion_snapshot"
            else:
                etype = "no_transition_snapshot"
            events.append(Event(
                event_id=str(uuid.uuid4()), event_type=etype, camera_id=cam,
                room_name="", recipient_id=rid, timestamp=now.isoformat(),
                track_id=tid, duration_secs=held,
                detail=posture.value if posture is not None else None,
                anyone=anyone))
        if burst.done():
            on_done(now)          # restart the 60-min quiet period (repeat the slot)
            burst.reset()
        return events
