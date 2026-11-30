#!/usr/bin/env python3
"""
Prove posture-change events are announced only once the new posture HOLDS.

2026-09-23 on the bench: someone pausing between steps flipped WALKING <->
STANDING every second, and each flip became a walking_started/_stopped event
with a cloud snapshot (77 in a day). A change is now announced only after the
new posture has held for settings.posture_event_dwell_secs.

Covered:
  a flip that comes back inside the hold time is never announced;
  a posture that holds is announced once, with the right event type;
  sit/stand transitions still fire after the hold;
  memory is bounded to the one person seen, whatever the tracker's id;
  with several people seen nothing is narrated, and the history is forgotten.

Pure python; no TensorRT. Runs on the dev box:

    python tests/test_posture_events.py
"""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace as NS

EDGE = Path(__file__).resolve().parents[1] / "edge"
sys.path.insert(0, str(EDGE))

from config.settings import settings                      # noqa: E402
from pose.posture_classifier import Posture                # noqa: E402
from rules import posture_rule                             # noqa: E402
from rules.posture_rule import PostureRule                 # noqa: E402

FAILURES: list[str] = []


def check(label: str, cond: bool) -> None:
    print(f"  {'ok  ' if cond else 'FAIL'}  {label}")
    if not cond:
        FAILURES.append(label)


NOW = [1000.0]
posture_rule.time.monotonic = lambda: NOW[0]      # a clock the test drives


class Ctx:
    def __init__(self) -> None:
        self.sighting = None
        self.others: list = []          # more people seen at the same time

    def people(self, _now):
        return ([self.sighting] if self.sighting is not None else []) + self.others


def see(ctx: Ctx, rule: PostureRule, posture: Posture, track: int = 1,
        advance: float = 0.5, x: float = 100.0) -> list[str]:
    NOW[0] += advance
    ctx.sighting = NS(camera_id="LIVING_ROOM",
                      track=NS(track_id=track, bbox=NS(x1=x, y1=100.0, x2=x + 80.0, y2=400.0)),
                      posture=posture)
    return [e.event_type for e in rule.evaluate(ctx)]


settings.posture_event_dwell_secs = 3.0
ctx, rule = Ctx(), PostureRule()

print("\n1. walking <-> standing flicker is not narrated")
out = see(ctx, rule, Posture.STANDING)                      # first sight
for _ in range(6):                                          # 1 s cycles
    out += see(ctx, rule, Posture.WALKING)
    out += see(ctx, rule, Posture.STANDING)
check("no event for sub-second flips", out == [])

print("\n2. a posture that holds is announced once")
out = []
for _ in range(10):                                         # 5 s of walking
    out += see(ctx, rule, Posture.WALKING)
check("walking_started exactly once", out == ["walking_started"])
out = []
for _ in range(10):
    out += see(ctx, rule, Posture.STANDING)
check("walking_stopped exactly once", out == ["walking_stopped"])

print("\n3. sit / stand still fire after the hold")
out = []
for _ in range(8):
    out += see(ctx, rule, Posture.SITTING)
check("sitting_down after it held", out == ["sitting_down"])
out = []
for _ in range(8):
    out += see(ctx, rule, Posture.STANDING)
check("standing_up after it held", out == ["standing_up"])

print("\n4. the person is remembered, not the tracker's id")
for tid in range(2, 50):
    see(ctx, rule, Posture.STANDING, track=tid)
check("state holds one entry, not 49", len(rule._changes._state) == 1)
out = []
for i in range(8):                       # sits down while the id keeps switching
    out += see(ctx, rule, Posture.SITTING, track=100 + i)
check("an id switch mid sit-down still announces it, once", out == ["sitting_down"])
out = []
for _ in range(8):
    out += see(ctx, rule, Posture.UNKNOWN)
for _ in range(8):
    out += see(ctx, rule, Posture.STANDING)
check("an unreadable posture is not a change (sitting -> unknown -> standing = one standing_up)",
      out == ["standing_up"])
ctx.sighting = None
check("nobody seen -> nothing", rule.evaluate(ctx) == [])

print("\n4b. lost for a moment while sitting down: still announced, once")
for _ in range(8):
    see(ctx, rule, Posture.STANDING, track=200)
out = see(ctx, rule, Posture.SITTING, track=200)
ctx.sighting = None
for _ in range(6):                       # 3 s nobody: hidden behind the desk
    NOW[0] += 0.5
    out += [e.event_type for e in rule.evaluate(ctx)]
for _ in range(8):                       # found again, same spot, a new track, seated
    out += see(ctx, rule, Posture.SITTING, track=201)
check("the sit-down is announced across the gap", out == ["sitting_down"])

print("\n4c. found again ELSEWHERE after a gap: the old posture is not trusted")
ctx.sighting = None
for _ in range(10):                      # 5 s unseen: stood up and walked off
    NOW[0] += 0.5
    rule.evaluate(ctx)
out = []
for _ in range(4):                       # appears at another desk, standing ...
    out += see(ctx, rule, Posture.STANDING, track=202, x=700.0)
for _ in range(8):                       # ... and sits there
    out += see(ctx, rule, Posture.SITTING, track=202, x=700.0)
check("the sit at the other desk is announced", out == ["sitting_down"])
ctx.sighting = None
NOW[0] += 11.0                           # a long absence
rule.evaluate(ctx)
out = []
for _ in range(8):
    out += see(ctx, rule, Posture.STANDING, track=203, x=700.0)
check("after a long absence the next sighting is only remembered", out == [])

print("\n4d. walking straight into a seat, and standing up straight into a walk")
out = []
for _ in range(8):
    out += see(ctx, rule, Posture.WALKING, track=203, x=700.0)
for _ in range(8):
    out += see(ctx, rule, Posture.SITTING, track=203, x=700.0)
for _ in range(8):
    out += see(ctx, rule, Posture.WALKING, track=203, x=700.0)
check("walking -> sitting is a sit-down; sitting -> walking a stand-up",
      out == ["walking_started", "sitting_down", "standing_up"])

print("\n5. several people: nothing narrated, history forgotten")
see(ctx, rule, Posture.STANDING)                            # one person again
ctx.others = [NS(camera_id="KITCHEN", track=NS(track_id=7), posture=Posture.SITTING)]
out = []
for _ in range(8):
    out += see(ctx, rule, Posture.SITTING)                  # sits while another is seen
check("two people seen: their sitting down is not narrated", out == [])
check("…and nothing is remembered", rule._changes._state == {} and rule._changes._pending == {})
ctx.others = []
out = []
for _ in range(8):
    out += see(ctx, rule, Posture.STANDING)
check("alone again: the first posture is only remembered, not announced", out == [])

print()
if FAILURES:
    print(f"{len(FAILURES)} check(s) FAILED:")
    for f in FAILURES:
        print(f"  - {f}")
    sys.exit(1)
print("All posture-event checks passed.")
