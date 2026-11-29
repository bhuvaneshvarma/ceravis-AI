"""
Person-moving snapshots — everyone is "a person" (2.0).

  1. a MOVING person triggers a snapshot; a STILL one does not (motion is the
     trigger, not the clock);
  2. EVERYONE counts — there is no recipient to leave out;
  3. a figure too small to see is not sent (the recorder's own size bar);
  4. several people share a camera's budget fairly, ONE per interval PER CAMERA;
  5. it is a cloud SNAPSHOT type, titled, never an alert, and nothing gates it;
     one event that fails to publish never stops the ones after it;
  6. one frame produces ONE picture: the ambient snapshot gives way;
  7. the text counts the others in view, and never names anyone;
  8. it says how many are moving: "3 people moving in Lounge", and the still
     ones are the others in view.

Run:  PYTHONPATH=edge python tests/test_person_motion.py
"""
import io
import pathlib
import sys
import time

import numpy as np

from common import clock
from config.settings import settings

settings.person_motion_interval_secs = 0.05      # test scale

from detection.detection_schema import BoundingBox        # noqa: E402
from ingestion.frame_buffer import FrameBuffer            # noqa: E402
from rules.person_motion_rule import PersonMotionRule     # noqa: E402
from rules.rule_context import RuleContext                # noqa: E402
from tracking.track_buffer import TrackBuffer             # noqa: E402
from tracking.track_schema import Track, TrackResult      # noqa: E402


failures: list[str] = []
_FID = [0]
ROOT = pathlib.Path(__file__).resolve().parents[1]


def check(label: str, ok: bool, detail: str = "") -> None:
    print(f"  {'ok  ' if ok else 'FAIL'}  {label}{('  — ' + detail) if detail else ''}")
    if not ok:
        failures.append(label)


def _world(frame_px=None):
    """frame_px=(w, h): give each camera a frame of that size, so the size bar
    can be judged; None = no frames (the gate stands aside)."""
    tracks = TrackBuffer()
    frames = FrameBuffer() if frame_px else None
    ctx = RuleContext(frames=frames, detections=None, tracks=tracks, poses=None,
                      postures=None, posture_tracker=None)
    return ctx, tracks, frames, frame_px


def _tick(bufs, people, cam="camA", box=(90, 300)):
    """people: {track_id: x_offset}. Boxes are 90x300 by default, so a 12px step
    is 0.04 of the box height — exactly the motion threshold."""
    ctx, tracks, frames, frame_px = bufs
    now = clock.now()
    _FID[0] += 1
    fid = _FID[0]
    if frames is not None:
        frames.update(cam, np.zeros((frame_px[1], frame_px[0], 3), np.uint8), fid, now, 10.0)
    out = [Track(track_id=tid, camera_id=cam, frame_id=fid, timestamp=now,
                 bbox=BoundingBox(x1=float(x), y1=100.0,
                                  x2=float(x + box[0]), y2=100.0 + box[1]),
                 confidence=0.9)
           for tid, x in people.items()]
    tracks.update(TrackResult(camera_id=cam, frame_id=fid, timestamp=now, tracks=out))


def _walk(rule, bufs, ticks, people_at, **kw):
    events = []
    for k in range(ticks):
        _tick(bufs, people_at(k), **kw)
        events += rule.evaluate(bufs[0])
        time.sleep(0.02)
    return events


print("\n1. a MOVING person triggers snapshots; a STILL one does not")
events = _walk(PersonMotionRule(), _world(), 8, lambda k: {7: 100 + k * 30})
kinds = [e.event_type for e in events]
check("person_motion_snapshot fired", "person_motion_snapshot" in kinds, str(kinds))
check("it carries the track", bool(events) and events[0].track_id == 7)
still = _walk(PersonMotionRule(), _world(), 10, lambda k: {7: 100})
check("no snapshots for a motionless person", not still,
      str([e.event_type for e in still]))

print("\n2. EVERYONE counts — nobody is left out")
got = _walk(PersonMotionRule(), _world(), 8, lambda k: {1: 100 + k * 30})
check("whoever moves is captured, whatever their track id", bool(got))
src = io.open(ROOT / "edge/rules/person_motion_rule.py", encoding="utf-8").read()
check("the rule asks about no identity at all",
      not any(w in src for w in ("identit", "recipient", "is_target")))

print("\n3. a figure too small to see is not sent")
small = _walk(PersonMotionRule(), _world(frame_px=(1920, 1080)), 8,
              lambda k: {7: 100 + k * 30}, box=(20, 60))   # 0.06% of the frame
check("a tiny box walking is not a snapshot", not small, str(len(small)))
big = _walk(PersonMotionRule(), _world(frame_px=(1920, 1080)), 8,
            lambda k: {7: 100 + k * 30}, box=(200, 500))   # 4.8% of the frame
check("a person-sized box walking is", bool(big))

print("\n4. people share the budget fairly; ONE per interval PER CAMERA")
rule = PersonMotionRule()
bufs = _world()
both, per_tick = [], []
for k in range(8):
    _tick(bufs, {7: 100 + k * 30, 8: 400 + k * 30})
    got = rule.evaluate(bufs[0])
    both += got
    per_tick.append(len(got))
    time.sleep(0.03)
check("both people get captured, not one of them forever",
      {e.track_id for e in both} == {7, 8}, str({e.track_id for e in both}))
check("never more than one snapshot in a tick", max(per_tick) <= 1, str(per_tick))

rule = PersonMotionRule()
bufs = _world()
settings.person_motion_interval_secs = 999.0
try:
    burst = []
    for k in range(10):
        # two people walking AND the tracker re-numbering one of them every 3
        # ticks (an ID switch mints a fresh never-snapped track) ...
        _tick(bufs, {7: 100 + k * 30, 100 + k // 3: 400 + k * 30})
        # ... and a third person walking in ANOTHER room, same minute
        _tick(bufs, {5: 100 + k * 30}, cam="camB")
        burst += rule.evaluate(bufs[0])
        time.sleep(0.02)
    per_cam = {c: sum(e.camera_id == c for e in burst) for c in ("camA", "camB")}
    check("exactly one on camA, however many people / track ids",
          per_cam["camA"] == 1, str(per_cam))
    check("the other camera gets its own one, not blocked by camA",
          per_cam["camB"] == 1, str(per_cam))
finally:
    settings.person_motion_interval_secs = 0.05

from config.settings import Settings                       # noqa: E402
check("the shipped default is one per minute per camera",
      Settings.model_fields["person_motion_interval_secs"].default == 60.0)

print("\n5. a titled cloud SNAPSHOT, never an alert, and nothing gates it")
pub = io.open(ROOT / "edge/alerts/cloud_alert_publisher.py", encoding="utf-8").read()
check("the publisher has no recipient gate",
      "recipient_only" not in pub and "NON_RECIPIENT" not in pub
      and "recipient_id" not in pub)
enr = io.open(ROOT / "edge/events/event_enricher.py", encoding="utf-8").read()
check("the enricher titles it, as info",
      '"person_motion_snapshot": ("info", "Person moving")' in enr)
check("it is a cloud SNAPSHOT type",
      "person_motion_snapshot" in settings.cloud_snapshot_event_types)
check("and NOT an alert type",
      "person_motion_snapshot" not in settings.cloud_alert_event_types)
eng = io.open(ROOT / "edge/rules/rule_engine.py", encoding="utf-8").read()
check("the rule is registered in the engine", "PersonMotionRule()" in eng)

import threading                                               # noqa: E402
from alerts.cloud_alert_publisher import CloudAlertPublisher   # noqa: E402
from events.event_bus import EventBus                          # noqa: E402
from schemas.event import Event                                # noqa: E402

bus, published = EventBus(), []
pub_obj = CloudAlertPublisher(bus, sender=None)


def _flaky(e):
    if e.event_id == "broken":
        raise RuntimeError("a snapshot that cannot be read")
    published.append(e.event_id)


pub_obj._publish = _flaky
pub_obj._running = True
worker = threading.Thread(target=pub_obj._run, daemon=True)
worker.start()
for eid in ("broken", "fall-after"):
    bus.publish(Event(event_id=eid, event_type="fall", camera_id="camA",
                      room_name="", timestamp=clock.now_iso(), track_id=1))
for _ in range(40):
    if published:
        break
    time.sleep(0.05)
pub_obj._running = False
worker.join(2)
check("one event that fails to publish never stops the ones after it",
      published == ["fall-after"], str(published))

print("\n6. one frame produces ONE picture")
from rules.rule_engine import RuleEngine                       # noqa: E402
from schemas.event import Event                                # noqa: E402


def _evt(kind, cam="camA", tid=1):
    return Event(event_id=kind, event_type=kind, camera_id=cam,
                 room_name="", timestamp=clock.now_iso(), track_id=tid)


merged = RuleEngine._merge_same_frame([_evt("standing_up", "camA", 1),
                                       _evt("person_motion_snapshot", "camA", 7)])
kinds = [e.event_type for e in merged]
check("the other event survives", "standing_up" in kinds, str(kinds))
check("the ambient snapshot of the SAME camera gives way",
      "person_motion_snapshot" not in kinds, str(kinds))
other_cam = RuleEngine._merge_same_frame([_evt("standing_up", "camA", 1),
                                          _evt("person_motion_snapshot", "camB", 7)])
check("one on ANOTHER camera is kept", len(other_cam) == 2,
      str([e.event_type for e in other_cam]))
alone = RuleEngine._merge_same_frame([_evt("person_motion_snapshot", "camA", 7)])
check("alone, it is never dropped", len(alone) == 1)

print("\n7. the text counts the others in view, never names anyone")
from events.event_enricher import EventEnricher                # noqa: E402

enricher = EventEnricher.__new__(EventEnricher)
ctx, tracks, _, _ = bufs = _world()
_tick(bufs, {1: 100, 7: 400})
check("one other person", enricher._co_present(_evt("fall", "camA", 1), ctx)
      == "1 other person in view")
_tick(bufs, {1: 100, 7: 400, 8: 500})
check("two others are counted, not listed",
      enricher._co_present(_evt("fall", "camA", 1), ctx) == "2 other people in view")
_tick(bufs, {1: 100})
check("alone in view -> no phrase",
      enricher._co_present(_evt("fall", "camA", 1), ctx) is None)

from types import SimpleNamespace                                    # noqa: E402
from alerts.alert_format import describe                             # noqa: E402

line = describe(SimpleNamespace(
    event_type="person_motion_snapshot", title="Person moving",
    room_name="LOUNGE", zone_name=None, detail=None,
    co_present="1 other person in view",
    timestamp="2026-09-09T08:33:00+05:30"))
check("the line is about a person, in the room", line.startswith("Person moving in Lounge"), line)
check("the count rides into the line", "· 1 other person in view" in line, line)
check("the cloud sends the ONE wording", "describe(event)" in pub)
check("no first name is read for the text", "firstName" not in pub)

print("\n8. it says how many people are moving in the room")
crowd = _walk(PersonMotionRule(), _world(), 8,
              lambda k: {1: 100 + k * 30, 2: 600 + k * 30, 3: 1100 + k * 30, 4: 1600})
check("three walking, one standing: one snapshot counting the three",
      bool(crowd) and crowd[0].people == 3, str([e.people for e in crowd]))
solo = _walk(PersonMotionRule(), _world(), 8, lambda k: {7: 100 + k * 30, 8: 900})
check("one walking: counted as one", bool(solo) and solo[0].people == 1)
ctx, tracks, _, _ = bufs = _world()
_tick(bufs, {1: 100, 2: 600, 3: 1100, 4: 1600})
ev = _evt("person_motion_snapshot", "camA", 1)
ev.people = 3
check("the others in view are the still ones only",
      enricher._co_present(ev, ctx) == "1 other person in view")
_tick(bufs, {1: 100, 2: 600, 3: 1100})
check("all of them moving -> nobody else in view", enricher._co_present(ev, ctx) is None)


def _line(people, co=None):
    return describe(SimpleNamespace(
        event_type="person_motion_snapshot", title="Person moving", room_name="LOUNGE",
        zone_name=None, detail=None, co_present=co, people=people,
        timestamp="2026-09-09T08:33:00+05:30"))


check("three moving", _line(3, "1 other person in view").startswith(
    "3 people moving in Lounge · 1 other person in view"), _line(3, "1 other person in view"))
check("one moving reads as before", _line(1).startswith("Person moving in Lounge")
      and _line(None).startswith("Person moving in Lounge"))


if failures:
    print(f"\n{len(failures)} FAILED: " + "; ".join(failures))
    sys.exit(1)
print("\nAll person-moving checks passed.")
