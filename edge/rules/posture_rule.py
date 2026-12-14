from __future__ import annotations

"""
Posture-transition events — the rule-engine face of the posture stream the
PostureTracker already maintains — narrated only while exactly ONE person is
seen (on all cameras together). With several people, whose posture changed
cannot be told apart reliably, so nothing is narrated (owner, 2026-11-28);
falls, stillness, moves and room changes still cover everyone.

Emits one snapshot-only event per CONFIRMED posture change:
  'standing_up'     : SITTING -> STANDING
  'sitting_down'    : STANDING -> SITTING
  'walking_started' : * -> WALKING
  'walking_stopped' : WALKING -> STANDING

This rule only narrates the transitions. The other depths of the same
signals live in their single owners: long-dwell welfare (frozen skeleton /
unchanged posture) is StillnessRule's job, location moves are
LocationRule's, and falls belong to the fall FSM via FallRule.

A change is narrated only once the new posture has HELD for
settings.posture_event_dwell_secs, so a brief flip (a pause between steps)
followed by a return is never announced at all. That confirmation is
PostureChanges, the ONE such check: PersonMotionRule (several people) uses it
too.

Someone else in view for a moment (a passer-by, a carer, one false box)
PAUSES the narration; it never erases the one person's history. Found alone
again where they were, the change they made meanwhile is announced; found
elsewhere, or after posture_event_gap_secs, the history starts fresh
(2026-12-14: a second person for a single tick wiped the history, and the
next sit-down was only remembered, never announced).
"""

import time
import uuid
from datetime import datetime

from common import clock
from config.settings import settings
from pose.posture_classifier import Posture
from schemas.event import Event
from rules.rule_context import RuleContext


class PostureChanges:
    """The ONE confirmation of a posture change, shared by the rules that report
    one: PostureRule (one person) and PersonMotionRule (several).

    A new posture counts only once it has HELD for
    settings.posture_event_dwell_secs, so a brief flip (a pause between steps)
    followed by a return is nothing. A first sighting is remembered, never a
    change, and UNKNOWN (unreadable) is never one.

    The rules read a posture once per tick, so a posture first read at one
    tick began up to a tick earlier: it has held the dwell once it is read on
    dwell / tick ticks running (3 ticks for 3 s). Counted from the first READ
    alone it needed a 4th tick, and a 3-second walk or stand was never
    announced (2026-12-14 replay: 8 of 38 held changes lost that way)."""

    TICK_SECS = 1.0     # the rule engine's tick (RuleEngine.TICK_HZ = 1)

    def __init__(self) -> None:
        self._state: dict = {}      # key -> the last confirmed posture
        self._pending: dict = {}    # key -> (candidate posture, monotonic since)

    def confirm(self, key, posture: Posture, mono: float) -> Posture | None:
        """The posture `key` changed FROM, once its new one has held; else None."""
        if posture == Posture.UNKNOWN:
            return None                        # unreadable is not a change
        prev = self._state.get(key)
        if prev is None:
            self._state[key] = posture         # first sight: remembered only
            return None
        if posture == prev:
            self._pending.pop(key, None)       # a flip that came back: nothing
            return None
        cand = self._pending.get(key)
        if cand is None or cand[0] != posture:
            self._pending[key] = (posture, mono)
            return None
        if mono - cand[1] + self.TICK_SECS < settings.posture_event_dwell_secs:
            return None
        self._pending.pop(key, None)
        self._state[key] = posture
        return prev

    def keep(self, keys) -> None:
        """Forget everyone not in `keys`."""
        for store in (self._state, self._pending):
            for key in [k for k in store if k not in keys]:
                store.pop(key, None)

    def clear(self) -> None:
        self._state.clear()
        self._pending.clear()


class PostureRule:
    def __init__(self) -> None:
        # Keyed by the camera, not the tracker's id: with one person in the
        # home an id switch in the middle of sitting down (the tracker
        # re-detects someone who bends, turns or is briefly hidden) must not
        # restart the history, or the sitting_down it was in the middle of is
        # never announced.
        self._changes = PostureChanges()
        self._alone_at = float("-inf")          # monotonic, last seen alone
        self._spot: tuple | None = None         # (camera, foot x, foot y, box h) then
        self._crowded = False                   # others were seen since then

    def evaluate(self, ctx: RuleContext) -> list[Event]:
        events: list[Event] = []
        now = clock.now()
        mono = time.monotonic()

        people = ctx.people(now)
        if len(people) != 1:
            # Several people: whose posture changed cannot be told apart, so
            # nothing is narrated. Nobody: the one person sitting down behind a
            # desk is lost for a few seconds and found again, already seated,
            # under a new track (office, 2026-11-29: two sits never announced).
            # Either way the one person's history WAITS posture_event_gap_secs
            # for them; after that the next lone sighting starts fresh.
            self._crowded = self._crowded or len(people) > 1
            if mono - self._alone_at > settings.posture_event_gap_secs:
                self._changes.clear()
            return []
        s = people[0]
        if ((self._crowded or mono - self._alone_at > self._GAP_SECS)
                and not self._same_spot(s)):
            # Found again ELSEWHERE after a gap: they stood up, walked and maybe
            # sat on the way, unseen — the history is stale (office, 11-29:
            # seated at one desk, lost 9 s, sat at another — never announced).
            # Alone again after others were seen, and not where the one person
            # was: this may be the other person — never compare the two.
            self._changes.clear()
        self._crowded = False
        self._alone_at = mono
        self._spot = self._where(s)
        camera_id, track_id = s.camera_id, s.track.track_id
        if s.posture != Posture.UNKNOWN:
            self._changes.keep({camera_id})    # only the one person's camera
        prev = self._changes.confirm(camera_id, s.posture, mono)
        if prev is not None:
            self._on_transition(events, camera_id, track_id, prev, s.posture, now)
        return events

    # A gap is more than a couple of 1 Hz ticks without the one person.
    _GAP_SECS = 2.0

    @staticmethod
    def _where(s) -> tuple:
        b = s.track.bbox
        return (s.camera_id, (b.x1 + b.x2) / 2.0, b.y2, max(1.0, b.y2 - b.y1))

    def _same_spot(self, s) -> bool:
        """Found again where they were last seen: same camera, the foot point
        within half a body height (the larger of the two boxes)."""
        if self._spot is None:
            return False
        cam, x, y, h = self._where(s)
        pcam, px, py, ph = self._spot
        return cam == pcam and ((x - px) ** 2 + (y - py) ** 2) ** 0.5 <= 0.5 * max(h, ph)

    # ----------------------------------------------------------------
    def _on_transition(
        self,
        events: list[Event],
        camera_id: str,
        track_id: int,
        old: Posture,
        new: Posture,
        now: datetime,
    ) -> None:
        # Each maps to a snapshot-only event; the publisher renders the arrow.
        # Walking is upright: a person who walks to a chair and sits at once
        # goes WALKING -> SITTING, and one who stands up and walks off goes
        # SITTING -> WALKING — a sit-down and a stand-up, never silence (office,
        # 2026-11-29).
        upright = (Posture.STANDING, Posture.WALKING)
        if old == Posture.SITTING and new in upright:
            events.append(self._make("standing_up", camera_id, now, track_id))
        elif old in upright and new == Posture.SITTING:
            events.append(self._make("sitting_down", camera_id, now, track_id))
        elif new == Posture.WALKING and old != Posture.WALKING:
            events.append(self._make("walking_started", camera_id, now, track_id))
        elif old == Posture.WALKING and new == Posture.STANDING:
            events.append(self._make("walking_stopped", camera_id, now, track_id))

    @staticmethod
    def _make(event_type: str, camera_id: str, now: datetime,
              track_id: int | None = None) -> Event:
        return Event(
            event_id=str(uuid.uuid4()),
            event_type=event_type,
            camera_id=camera_id,
            room_name="",
            timestamp=now.isoformat(),
            track_id=track_id,
        )
