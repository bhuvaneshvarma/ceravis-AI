from __future__ import annotations

"""
Long-dwell welfare checks, for EVERY person seen.

Each is a repeating **75-minute slot**: WINDOW minutes quiet, then one snapshot
per minute for the next COUNT minutes, then the slot resets and repeats.

  • NO MOTION — a person's **whole body is frozen**: nothing of them has moved
    for the full window. The serious case (possible collapse /
    unconsciousness): a CRITICAL `no_motion` alert fires at the window mark, then
    a `no_motion_snapshot` every minute to the end of the slot. Checked for
    everyone, each person on their own clock.
  • NO TRANSITION — a person is still moving/active but hasn't changed posture
    (e.g. sitting on the couch knitting for hours) for the window. Snapshot-only
    `no_transition_snapshot` burst; NO alert. Narrated only while exactly ONE
    person is seen (like the posture transitions); suppressed while NO MOTION is
    active, so a frozen person only raises the emergency, not the routine check.

Definitions:
  - "motion" = the verdict of rules/person_motion.py — a fixed-ROI pixel
    signature (primary, sensitive) fused with a conservative pose-keypoint
    channel, behind M-of-N hysteresis. That module owns the whole signal and
    documents why the previous max-over-keypoints statistic made no_motion
    unreachable: it called 72.9% of ticks "motion" on a motionless person.

    This is what makes NO MOTION mean *the body is genuinely immobile* while
    still detecting the minute movements that keep a seated, active person out
    of it: a person knitting keeps resetting the clock with their hands, which
    the pixel channel sees at a 2.3x margin over sensor noise.
  - "transition" = the posture LABEL (sitting/standing/walking) changing.

A person is followed by their track on one camera; a person no longer seen is
forgotten, so their clocks start again when they are seen next.
"""

import uuid
from datetime import datetime

from common import clock
from config.settings import settings
from ingestion import illumination
from pose.posture_classifier import Posture
from rules.person_motion import PersonMotionDetector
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
    """One person's two clocks and the motion detector that runs one of them."""

    def __init__(self) -> None:
        self.motion = PersonMotionDetector()
        self.still: float = 0.0                       # secs frozen, from the detector
        self.posture: Posture | None = None
        self.posture_since: datetime | None = None    # held since
        self.nm = _Burst()                            # no-motion burst
        self.nt = _Burst()                            # no-transition burst
        self.verdict = None                           # observability (/ai/stillness)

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


class StillnessRule:
    FRESH_SECS = 5.0     # ignore stale per-camera track results (idle cameras)

    def __init__(self) -> None:
        # (camera_id, track_id) -> that person's clocks. Pruned every tick
        # against who is seen, so it never grows with rising track ids.
        self._people: dict[tuple[str, int], _Person] = {}

    def evaluate(self, ctx: RuleContext) -> list[Event]:
        now = clock.now()
        people = ctx.people(now, self.FRESH_SECS)
        alone = len(people) == 1
        events: list[Event] = []
        seen: set[tuple[str, int]] = set()
        window = settings.stillness_window_secs

        for s in people:
            cam, tid = s.camera_id, s.track.track_id
            key = (cam, tid)
            seen.add(key)
            p = self._people.get(key)
            if p is None:
                p = self._people[key] = _Person()

            frame = None
            if ctx.frames is not None:
                fd = ctx.frames.get(cam)
                frame = fd.frame if fd is not None else None
            p.verdict = p.motion.update(cam, s.keypoints, s.track.bbox, frame, now,
                                        scene_epoch=illumination.epoch(cam))
            if p.verdict.moving:
                p.nm.reset()
            p.still = p.verdict.still_secs
            p.track_posture(s.posture, now)

            # NO MOTION (frozen) takes priority — it's the emergency, for anyone.
            # Completing the slot restarts BOTH clocks, so a still-frozen person
            # keeps raising no_motion, never falling through to no_transition.
            if p.still >= window:
                events += self._burst(p.nm, now, cam, tid, p.restart_motion_and_posture,
                                      held=p.still)
            # else NO TRANSITION (active but posture unchanged), one person only
            elif alone and p.posture_held(now) >= window and s.posture in _HELD:
                events += self._burst(p.nt, now, cam, tid, p.restart_posture,
                                      held=p.posture_held(now), posture=s.posture)

        for key in [k for k in self._people if k not in seen]:
            del self._people[key]
        return events

    # ---- observability ----------------------------------------------
    def status(self, now: datetime | None = None) -> list[dict]:
        """Every person's two clocks, the stillest first (/ai/stillness)."""
        now = now or clock.now()
        out = [{"camera_id": cam, "track_id": tid, "still_secs": p.still,
                "posture": p.posture.value if p.posture else None,
                "posture_held_secs": p.posture_held(now), "verdict": p.verdict}
               for (cam, tid), p in self._people.items()]
        return sorted(out, key=lambda r: r["still_secs"], reverse=True)

    # ---- burst emission ---------------------------------------------
    @staticmethod
    def _burst(burst: _Burst, now, cam, tid, on_done, *, held: float,
               posture: Posture | None = None) -> list[Event]:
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
                room_name="", timestamp=now.isoformat(),
                track_id=tid, duration_secs=held,
                detail=posture.value if posture is not None else None))
        if burst.done():
            on_done(now)          # restart the 60-min quiet period (repeat the slot)
            burst.reset()
        return events
