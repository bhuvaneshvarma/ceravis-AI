from __future__ import annotations

"""
Snapshots of people while they are MOVING — everyone is "a person" (2.0).

Motion is the trigger, not the clock: someone asleep on the sofa sends nothing,
someone walking around is seen. With several people in the home this keeps the
activity picture that the one-person posture events cannot give (owner,
2026-11-28).

Three gates, each answering a different way this can go wrong:

  FRESH       a track from a frozen buffer is not somebody standing there;
              idle cameras keep their last TrackResult forever.
  MOVING      scale-normalised box displacement over a short window, with
              M-of-N hysteresis so one noisy box is not "motion".
  BIG ENOUGH  the person's box covers at least record_min_person_area_frac of
              the frame — the recorder's own "this is someone" bar, so a figure
              too small to see in the picture is not sent as evidence.

And one budget: at most ONE snapshot per `person_motion_interval_secs` PER
CAMERA (default 60 s), however many people move in that room and however often
the tracker re-numbers them — a per-track limit cannot bound volume, since one
id switch mints a fresh "never snapped" track. When several people are eligible
on one camera in the same tick, the one photographed least recently takes the
slot, so two people walking around alternate instead of one being captured
forever. The rule engine drops this snapshot when the same camera produced
another event in the same tick: one moment, one picture.
"""

import time
import uuid
from collections import deque

from common import clock
from config.settings import settings
from rules.rule_context import RuleContext
from schemas.event import Event


class PersonMotionRule:
    """Motion-gated snapshots of anyone moving, one per interval per camera."""

    def __init__(self) -> None:
        # (camera_id, track_id) -> state. Pruned against the live track set every
        # tick — a per-track dict keyed on a rising track_id is the leak shape
        # that already bit PostureBuffer.
        self._boxes: dict[tuple, tuple] = {}        # last seen box centre
        self._moves: dict[tuple, deque] = {}        # recent moving/still verdicts
        self._last_snap: dict[tuple, float] = {}    # monotonic, per track (fairness)
        self._last_cam: dict[str, float] = {}       # monotonic, per-camera budget

    # ---- main ---------------------------------------------------------
    def evaluate(self, ctx: RuleContext) -> list[Event]:
        if not settings.person_motion_snapshots_enabled:
            return []
        now = clock.now()
        candidates: list[tuple] = []
        seen: set[tuple] = set()

        for camera_id, result in ctx.fresh_tracks(now).items():
            frame_area = self._frame_area(ctx, camera_id)
            for track in result.tracks:
                key = (camera_id, track.track_id)
                seen.add(key)
                if not ctx.is_person(camera_id, track):
                    continue
                if not self._moving(key, track.bbox):
                    continue
                if not self._big_enough(track.bbox, frame_area):
                    continue
                candidates.append(key)

        self._prune(seen)
        events: list[Event] = []
        for camera_id in {cam for cam, _ in candidates}:
            if not self._due(camera_id):
                continue
            # Fairness: the person photographed least recently (never = first);
            # the text counts everyone moving here ("3 people moving in Lounge").
            movers = [k for k in candidates if k[0] == camera_id]
            _, track_id = min(movers, key=lambda k: self._last_snap.get(k, float("-inf")))
            self._mark((camera_id, track_id))
            events.append(Event(
                event_id=str(uuid.uuid4()),
                event_type="person_motion_snapshot",
                camera_id=camera_id,
                room_name="",                      # filled by EventEnricher
                timestamp=now.isoformat(),
                track_id=track_id,
                people=len(movers),
            ))
        return events

    # ---- motion --------------------------------------------------------
    def _moving(self, key: tuple, bbox) -> bool:
        """Scale-normalised displacement with M-of-N hysteresis.

        Normalising by box HEIGHT is what makes one threshold work at both ends
        of a room: a person near the camera covers far more pixels per step than
        the same stride at the far wall. M-of-N rather than N-consecutive because
        real movement is intermittent — someone pauses mid-stride — while box
        jitter is independent tick to tick and cancels."""
        cur = ((bbox.x1 + bbox.x2) / 2.0, (bbox.y1 + bbox.y2) / 2.0)
        h = max(1.0, bbox.y2 - bbox.y1)
        prev = self._boxes.get(key)
        self._boxes[key] = cur

        win = self._moves.get(key)
        if win is None or win.maxlen != settings.person_motion_window:
            win = deque(win or (), maxlen=max(1, settings.person_motion_window))
            self._moves[key] = win
        if prev is None:
            return False                           # first sighting is not motion

        moved = (((cur[0] - prev[0]) ** 2 + (cur[1] - prev[1]) ** 2) ** 0.5) / h
        win.append(1 if moved >= settings.person_motion_frac else 0)
        return sum(win) >= settings.person_motion_hits

    # ---- size ----------------------------------------------------------
    @staticmethod
    def _frame_area(ctx: RuleContext, camera_id: str) -> float | None:
        fd = ctx.frames.get(camera_id) if ctx.frames is not None else None
        if fd is None:
            return None
        h, w = fd.frame.shape[:2]
        return float(h * w) if h and w else None

    @staticmethod
    def _big_enough(bbox, frame_area: float | None) -> bool:
        """The recorder's own bar for "this is someone": no frame to measure
        against means no gate, never a block."""
        if not frame_area:
            return True
        area = max(0.0, bbox.x2 - bbox.x1) * max(0.0, bbox.y2 - bbox.y1)
        return area / frame_area >= settings.record_min_person_area_frac

    # ---- rate limit ----------------------------------------------------
    def _due(self, camera_id: str) -> bool:
        """ONE budget per camera: a snapshot at most every interval seconds.
        Bounds volume absolutely, so a busy hallway can never crowd a fall
        alert out of the outbox's sliding window."""
        last = self._last_cam.get(camera_id, float("-inf"))
        return (time.monotonic() - last) >= settings.person_motion_interval_secs

    def _mark(self, key: tuple) -> None:
        now = time.monotonic()
        self._last_snap[key] = now                 # fairness between people
        self._last_cam[key[0]] = now               # that camera's budget

    # ---- housekeeping --------------------------------------------------
    def _prune(self, seen: set) -> None:
        for store in (self._boxes, self._moves, self._last_snap):
            for key in [k for k in store if k not in seen]:
                store.pop(key, None)
