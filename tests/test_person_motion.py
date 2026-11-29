"""
Person moving — with two or more people in view, ONE merged snapshot when
people change posture (owner, 2026-11-30).

  1. only a posture CHANGE counts: a hand movement, a first sighting and a
     brief flip send nothing;
  2. with one person in view nothing is sent (PostureRule narrates), and a
     burst that drops to one person is dropped;
  3. every camera's changes in a burst are ONE alert, its photo from the
     busiest room;
  4. at most one per interval OVERALL; changes in the cooldown are not saved up;
  5. a lying down whose fall already alerted is not counted again; getting up
     is a change;
  6. a titled cloud SNAPSHOT, never an alert, and nothing gates it; one event
     that fails to publish never stops the ones after it;
  7. one frame produces ONE picture: the snapshot gives way;
  8. the text counts the movers room by room and the others in view, and never
     names anyone.

Run:  PYTHONPATH=edge python tests/test_person_motion.py
"""
import io
import pathlib
import sys
import time
from types import SimpleNamespace as NS

from common import clock
from config.settings import Settings, settings
from pose.posture_classifier import Posture
from rules import person_motion_rule
from rules.person_motion_rule import PersonMotionRule

failures: list[str] = []
ROOT = pathlib.Path(__file__).resolve().parents[1]
NOW = [1000.0]
person_motion_rule.time = NS(monotonic=lambda: NOW[0])   # a clock the test drives
settings.posture_event_dwell_secs = 3.0
settings.person_motion_gather_secs = 5.0
settings.person_motion_interval_secs = 60.0

S, SIT, W, F = Posture.STANDING, Posture.SITTING, Posture.WALKING, Posture.FALLEN


def check(label: str, ok: bool, detail: str = "") -> None:
    print(f"  {'ok  ' if ok else 'FAIL'}  {label}{('  — ' + detail) if detail else ''}")
    if not ok:
        failures.append(label)


class Home:
    """Who is seen, where, in which posture; whose fall has alerted."""

    def __init__(self, **people) -> None:
        self.people = dict(people)       # "camA_1" -> Posture
        self.alerted: set = set()
        self.posture_tracker = NS(fall_alerted=lambda c, t: (c, t) in self.alerted)

    def __call__(self, _now):            # ctx.people(now)
        out = []
        for key, posture in self.people.items():
            cam, tid = key.rsplit("_", 1)
            out.append(NS(camera_id=cam, track=NS(track_id=int(tid)), posture=posture))
        return out


def run(rule, home, secs=1, **changes):
    """Set postures, then run the 1 Hz rule for `secs` seconds."""
    home.people.update(changes)
    ctx = NS(people=home, posture_tracker=home.posture_tracker)
    out = []
    for _ in range(int(secs)):
        NOW[0] += 1.0
        out += rule.evaluate(ctx)
    return out


def settled(*people):
    """A rule and a home whose people have been seen (first sightings done)."""
    home = Home(**{p: S for p in people})
    rule = PersonMotionRule()
    run(rule, home, 2)
    return rule, home


print("\n1. only a posture CHANGE counts")
rule, home = settled("camA_1", "camA_2")
check("standing still together: nothing", run(rule, home, 20) == [])
rule, home = settled("camA_1", "camA_2")
out = run(rule, home, 12, camA_1=SIT)
check("one sits down -> one snapshot", [e.event_type for e in out] == ["person_motion_snapshot"],
      str([e.event_type for e in out]))
check("it is about the person who moved", bool(out) and out[0].track_id == 1 and out[0].people == 1)
rule, home = PersonMotionRule(), Home(camA_1=SIT, camA_2=S)
check("a first sighting is not a change", run(rule, home, 12) == [])
rule, home = settled("camA_1", "camA_2")
flip = run(rule, home, 2, camA_1=W) + run(rule, home, 12, camA_1=S)
check("a 2 s flip (a pause between steps) is not a change", flip == [])
rule, home = settled("camA_1", "camA_2")
check("unreadable is not a change", run(rule, home, 12, camA_1=Posture.UNKNOWN) == []
      and run(rule, home, 12, camA_1=S) == [])
src = io.open(ROOT / "edge/rules/person_motion_rule.py", encoding="utf-8").read()
check("no box-motion gate is left: a hand movement moves no posture",
      "bbox" not in src and "person_motion_frac" not in src)
check("its settings are gone", not any(f in Settings.model_fields for f in (
    "person_motion_frac", "person_motion_window", "person_motion_hits")))
check("the rule asks about no identity at all",
      not any(w in src for w in ("identit", "recipient", "is_target")))
check("one confirmation of a change, shared with PostureRule", "PostureChanges" in src)

print("\n2. one person in view: nothing (PostureRule narrates)")
rule, home = settled("camA_1")
check("alone, a sit down is not sent here", run(rule, home, 12, camA_1=SIT) == [])
rule, home = settled("camA_1", "camB_5")
out = run(rule, home, 5, camA_1=SIT)              # confirmed, burst open
home.people.pop("camB_5")
out += run(rule, home, 10)
check("a burst that dropped to one person is dropped", out == [], str(out))
rule, home = settled("camA_1", "camB_5")
out = run(rule, home, 5, camA_1=SIT)              # confirmed, burst open
missed = home.people.pop("camB_5")
out += run(rule, home, 1)                         # one missed detection ...
home.people["camB_5"] = missed
out += run(rule, home, 8)
check("... does not end a burst", len(out) == 1, str(len(out)))

print("\n3. the whole home is ONE alert, its photo from the busiest room")
rule, home = settled("camA_1", "camA_2", "camA_3", "camB_5")
out = run(rule, home, 2, camB_5=W)                # camB first ...
out += run(rule, home, 12, camA_1=SIT, camA_2=SIT)   # ... two in camA, 2 s later
check("one alert for both rooms", len(out) == 1, str(len(out)))
ev = out[0] if out else NS(camera_id=None, people=None, moving_elsewhere=None, track_id=None)
check("the photo is the busiest room's", ev.camera_id == "camA", str(ev.camera_id))
check("it counts the two moving there", ev.people == 2, str(ev.people))
check("and the other room rides along", ev.moving_elsewhere == {"camB": 1}, str(ev.moving_elsewhere))
rule, home = settled("camA_1", "camA_2", "camA_3", "camB_5")
out = run(rule, home, 12, camA_1=SIT, camB_5=SIT)
check("a tie goes to the room with more people in view",
      bool(out) and out[0].camera_id == "camA", str([e.camera_id for e in out]))

print("\n4. at most one per interval OVERALL")
rule, home = settled("camA_1", "camA_2", "camB_5")
first = run(rule, home, 12, camA_1=SIT)
mid = run(rule, home, 20, camA_1=S) + run(rule, home, 20, camB_5=SIT, camA_2=W)
check("one sent", len(first) == 1)
check("the rest of the minute sends nothing, on any camera", mid == [], str(len(mid)))
late = run(rule, home, 30)
check("changes in the cooldown are not saved up", late == [], str(len(late)))
after = run(rule, home, 12, camA_1=SIT)
check("after the minute, a new change is sent", len(after) == 1)
check("the shipped default is one per minute",
      Settings.model_fields["person_motion_interval_secs"].default == 60.0)
storm = settled("camA_1", "camA_2", "camB_5", "camC_9")
n = 0
for k in range(600):                              # 10 min of people changing
    p = (S, SIT, W)[k // 4 % 3]
    n += len(run(*storm, 1, **{key: p for key in ("camA_1", "camA_2", "camB_5", "camC_9")}))
check("10 min of four people on three cameras moving: at most 10 alerts", n <= 10, str(n))

print("\n5. a fall alerts on its own; it is not counted again")
rule, home = settled("camA_1", "camA_2")
home.alerted.add(("camA", 1))
check("lying down after a fall alert: not counted", run(rule, home, 12, camA_1=F) == [])
home.alerted.clear()
check("getting up is a change", len(run(rule, home, 12, camA_1=S)) == 1)
rule, home = settled("camA_1", "camA_2")
check("lying down with no alert is a change", len(run(rule, home, 12, camA_1=F)) == 1)

print("\n6. a titled cloud SNAPSHOT, never an alert, and nothing gates it")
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

print("\n7. one frame produces ONE picture")
from rules.rule_engine import RuleEngine                       # noqa: E402


def _evt(kind, cam="camA", tid=1):
    return Event(event_id=kind, event_type=kind, camera_id=cam,
                 room_name="", timestamp=clock.now_iso(), track_id=tid)


merged = RuleEngine._merge_same_frame([_evt("fall", "camA", 1),
                                       _evt("person_motion_snapshot", "camA", 7)])
kinds = [e.event_type for e in merged]
check("the other event survives", "fall" in kinds, str(kinds))
check("the snapshot of the SAME camera gives way",
      "person_motion_snapshot" not in kinds, str(kinds))
other_cam = RuleEngine._merge_same_frame([_evt("fall", "camA", 1),
                                          _evt("person_motion_snapshot", "camB", 7)])
check("one on ANOTHER camera is kept", len(other_cam) == 2,
      str([e.event_type for e in other_cam]))
alone = RuleEngine._merge_same_frame([_evt("person_motion_snapshot", "camA", 7)])
check("alone, it is never dropped", len(alone) == 1)

print("\n8. the text: movers room by room, the others in view, never a name")
from alerts.alert_format import describe                       # noqa: E402
from detection.detection_schema import BoundingBox             # noqa: E402
from events.event_enricher import EventEnricher                # noqa: E402
from rules.rule_context import RuleContext                     # noqa: E402
from tracking.track_buffer import TrackBuffer                  # noqa: E402
from tracking.track_schema import Track, TrackResult           # noqa: E402

ROOMS = {"camA": "LOUNGE", "camB": "LIVING_ROOM", "camC": "KITCHEN", "camA2": "LOUNGE"}
enricher = EventEnricher.__new__(EventEnricher)
enricher._cams = NS(get_by_id=lambda c: NS(room_name=ROOMS[c]) if c in ROOMS else None)
tracks = TrackBuffer()
ctx = RuleContext(frames=None, detections=None, tracks=tracks, poses=None,
                  postures=None, posture_tracker=None)


def _seen(ids, cam="camA"):
    now = clock.now()
    tracks.update(TrackResult(camera_id=cam, frame_id=1, timestamp=now, tracks=[
        Track(track_id=t, camera_id=cam, frame_id=1, timestamp=now,
              bbox=BoundingBox(x1=100.0 * t, y1=100.0, x2=100.0 * t + 90, y2=400.0),
              confidence=0.9) for t in ids]))


def _pm(people=None, elsewhere=None, zone=None):
    ev = _evt("person_motion_snapshot", "camA", 1)
    ev.room_name, ev.zone_name, ev.title = "LOUNGE", zone, "Person moving"
    ev.people, ev.moving_elsewhere = people, elsewhere
    return ev


_seen([1, 7])
check("one other person", enricher._co_present(_evt("fall"), ctx) == "1 other person in view")
_seen([1, 7, 8])
check("two others are counted, not listed",
      enricher._co_present(_evt("fall"), ctx) == "2 other people in view")
_seen([1])
check("alone in view -> no phrase", enricher._co_present(_evt("fall"), ctx) is None)
_seen([1, 2, 3, 4])
ev = _pm(people=3)
check("the others in view are the ones who did not move",
      enricher._co_present(ev, ctx) == "1 other person in view")

ev = _pm(people=2, elsewhere={"camB": 1, "camC": 2}, zone="SOFA")
ev.co_present = "1 other person in view"
enricher._name_other_rooms(ev)
line = describe(ev)
check("the merged line", line.startswith(
    "2 people moving in Lounge · 1 other person in view · 1 moving in Living Room · "
    "2 moving in Kitchen"), line)
check("one person's area is not given for several", "Sofa" not in line, line)
ev = _pm(people=1, elsewhere={"camA2": 1})
enricher._name_other_rooms(ev)
check("a second camera in the SAME room adds to its count",
      ev.people == 2 and describe(ev).startswith("2 people moving in Lounge"), describe(ev))
ev = _pm(zone="SOFA")
check("one moving reads as before, with the area",
      describe(ev).startswith("Person moving in Lounge (Sofa)"), describe(ev))
check("the cloud sends the ONE wording", "describe(event)" in pub)
check("no first name is read for the text", "firstName" not in pub)


if failures:
    print(f"\n{len(failures)} FAILED: " + "; ".join(failures))
    sys.exit(1)
print("\nAll person-moving checks passed.")
