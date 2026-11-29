"""
Local test for the LocationRule (no TRT needed) — one mechanism, two depths,
for everyone: room (a person who left one room settles in another) and area
(zone inside the camera).

Run:  PYTHONPATH=edge python tests/test_location.py
"""
import sys
from contextlib import contextmanager
from datetime import timedelta
from itertools import count
from types import SimpleNamespace

# the details carry a "→"; don't die on cp1252 Windows consoles
sys.stdout.reconfigure(encoding="utf-8", errors="replace")

from config.settings import settings
from detection.detection_schema import BoundingBox
from pose.pose_buffer import PoseBuffer
from pose.posture_buffer import PostureBuffer
from pose.posture_classifier import PostureTracker
from rules.location_rule import LocationRule
from rules.rule_context import RuleContext
from tracking.track_buffer import TrackBuffer
from tracking.track_schema import Track, TrackResult
from common import clock                       # noqa: E402


_FID = count(1)

ROOMS = {"camA": "Kitchen", "camB": "Living room", "camC": "Kitchen", "camD": "Bedroom"}


class _Cams:
    def get_by_id(self, cid):
        return SimpleNamespace(room_name=ROOMS.get(cid, ""))


class _Zones:
    """Zone stub: area_for returns whatever the test sets as `current`."""
    def __init__(self) -> None:
        self.current: str | None = None

    def area_for(self, cam, x, y):
        return self.current


def _world():
    tracks = TrackBuffer()
    ctx = RuleContext(frames=None, detections=None, tracks=tracks,
                      poses=PoseBuffer(), postures=PostureBuffer(),
                      posture_tracker=PostureTracker())
    return ctx, tracks


def _show(bufs, cam: str, *tids: int) -> None:
    """What camera `cam` sees now: these people (none = an empty room)."""
    _, tracks = bufs
    now = clock.now()
    fid = next(_FID)
    tracks.update(TrackResult(
        camera_id=cam, frame_id=fid, timestamp=now,
        tracks=[Track(track_id=t, camera_id=cam, frame_id=fid, timestamp=now,
                      bbox=BoundingBox(x1=150 + 300 * i, y1=80, x2=260 + 300 * i, y2=480),
                      confidence=0.9) for i, t in enumerate(tids)]))


@contextmanager
def _clock():
    """Yields later(secs): every clock.now() reader moves on by secs (a camera
    left out of _run meanwhile stops delivering)."""
    real, shift = clock.now, [0.0]
    clock.now = lambda: real() + timedelta(seconds=shift[0])
    try:
        yield lambda secs: shift.__setitem__(0, shift[0] + secs)
    finally:
        clock.now = real


def _run(rule, bufs, ticks: int, **seen) -> list:
    """`ticks` rule ticks with each camera showing the given people."""
    out = []
    for _ in range(ticks):
        for cam, tids in seen.items():
            _show(bufs, cam, *tids)
        out += rule.evaluate(bufs[0])
    return [(e.event_type, e.detail) for e in out]


def test_room_transition_fires_once():
    rule = LocationRule(camera_config=_Cams(), zone_resolver=_Zones())
    bufs = _world()
    events = _run(rule, bufs, 5, camA=[1])                 # settled in the Kitchen
    events += _run(rule, bufs, 5, camA=[], camB=[7])       # walks to the Living room
    print(f"[room move] events={events}")
    assert events == [("room_transition", "Kitchen → Living room")], \
        "exactly one debounced room_transition with the arrow detail"
    print("[room move] PASS")


def test_same_room_other_camera_is_silent():
    rule = LocationRule(camera_config=_Cams(), zone_resolver=_Zones())
    bufs = _world()
    events = _run(rule, bufs, 5, camA=[1])                 # Kitchen
    events += _run(rule, bufs, 5, camA=[], camC=[9])       # ALSO Kitchen
    print(f"[same room] events={events}")
    assert not events, "two cameras in the same room must not raise a move"
    print("[same room] PASS")


def test_track_restart_is_not_a_move():
    rule = LocationRule(camera_config=_Cams(), zone_resolver=_Zones())
    bufs = _world()
    events = _run(rule, bufs, 5, camA=[1])                 # Kitchen
    events += _run(rule, bufs, 1, camA=[])                 # lost for a moment
    events += _run(rule, bufs, 5, camA=[2])                # re-found with a new id
    events += _run(rule, bufs, 5, camB=[4])                # someone else, Living room
    print(f"[track restart] events={events}")
    assert not events, ("a re-found track consumes its own departure: no move, and "
                        "no later arrival elsewhere inherits it")
    print("[track restart] PASS")


def test_several_people():
    rule = LocationRule(camera_config=_Cams(), zone_resolver=_Zones())
    bufs = _world()
    events = _run(rule, bufs, 5, camA=[1], camB=[5])       # one in each room
    events += _run(rule, bufs, 5, camA=[], camB=[5, 8])    # the Kitchen one walks over
    print(f"[several people] events={events}")
    assert events == [("room_transition", "Kitchen → Living room")], \
        "the arrival is the move; the person already there raises nothing"
    print("[several people] PASS")


def test_arrival_after_the_gap_is_not_a_move():
    rule = LocationRule(camera_config=_Cams(), zone_resolver=_Zones())
    bufs = _world()
    saved = settings.room_transition_max_gap_secs
    settings.room_transition_max_gap_secs = -1.0           # every departure too old
    try:
        events = _run(rule, bufs, 5, camA=[1])
        events += _run(rule, bufs, 5, camA=[], camB=[7])
    finally:
        settings.room_transition_max_gap_secs = saved
    print(f"[after the gap] events={events}")
    assert not events, "someone arriving long after another left did not move from there"
    print("[after the gap] PASS")


def test_handover_within_one_tick():
    rule = LocationRule(camera_config=_Cams(), zone_resolver=_Zones())
    bufs = _world()
    events = _run(rule, bufs, 5, camA=[1], camB=[])        # Kitchen
    events += _run(rule, bufs, 1, camA=[1], camB=[7])      # the doorway: on both cameras
    events += _run(rule, bufs, 5, camA=[], camB=[7])       # gone from the Kitchen
    print(f"[handover tick] events={events}")
    assert events == [("room_transition", "Kitchen → Living room")],         "a departure in the tick the arrival settles is a handover"
    print("[handover tick] PASS")


def test_arrival_never_waits_for_a_later_departure():
    rule = LocationRule(camera_config=_Cams(), zone_resolver=_Zones())
    bufs = _world()
    events = _run(rule, bufs, 5, camA=[1], camB=[])        # one person in the Kitchen
    events += _run(rule, bufs, 3, camA=[1], camB=[7])      # someone settles in the Living room
    events += _run(rule, bufs, 5, camA=[], camB=[7])       # then the Kitchen one leaves
    print(f"[later departure] events={events}")
    assert not events, ("whoever leaves after an arrival settled may be someone else "
                        "(one camera must not see into another's room)")
    print("[later departure] PASS")


def test_several_origin_rooms_is_no_move():
    rule = LocationRule(camera_config=_Cams(), zone_resolver=_Zones())
    bufs = _world()
    events = _run(rule, bufs, 5, camA=[1], camD=[2], camB=[])   # Kitchen and Bedroom
    events += _run(rule, bufs, 2, camA=[], camD=[], camB=[])    # both leave
    events += _run(rule, bufs, 5, camA=[], camD=[], camB=[7])   # someone settles in the Living room
    events += _run(rule, bufs, 5, camA=[], camD=[], camB=[7, 8])  # then a second one
    print(f"[several origins] events={events}")
    assert not events, ("who came from which room cannot be told: no move, and the "
                        "departures are dropped, not paired with the next arrival")
    print("[several origins] PASS")


def test_two_from_one_room_are_two_moves():
    rule = LocationRule(camera_config=_Cams(), zone_resolver=_Zones())
    bufs = _world()
    events = _run(rule, bufs, 5, camA=[1, 2], camB=[])     # two in the Kitchen
    events += _run(rule, bufs, 5, camA=[], camB=[7, 8])    # both walk over
    print(f"[two from one room] events={events}")
    assert events == [("room_transition", "Kitchen → Living room")] * 2,         "one departure explains one arrival"
    print("[two from one room] PASS")


def test_camera_going_blind_is_not_leaving():
    rule = LocationRule(camera_config=_Cams(), zone_resolver=_Zones())
    bufs = _world()
    with _clock() as later:
        events = _run(rule, bufs, 5, camA=[1], camB=[])    # Kitchen
        later(LocationRule.FRESH_SECS + 1)                 # the Kitchen camera stops delivering
        events += _run(rule, bufs, 5, camB=[7])            # someone settles in the Living room
        events += _run(rule, bufs, 5, camA=[3], camB=[7])  # Kitchen back: the same person, a new id
        events += _run(rule, bufs, 5, camA=[3], camB=[7], camD=[9])  # someone in the Bedroom
    print(f"[camera blind] events={events}")
    assert not events, ("a camera that went blind is not its people leaving; back, its "
                        "new track is a restart and leaves nothing behind")
    print("[camera blind] PASS")

    rule = LocationRule(camera_config=_Cams(), zone_resolver=_Zones())
    bufs = _world()
    with _clock() as later:
        events = _run(rule, bufs, 5, camA=[1], camB=[])    # Kitchen
        later(settings.room_transition_max_gap_secs + 1)   # blind past the gap
        events += _run(rule, bufs, 2, camB=[])
        events += _run(rule, bufs, 2, camA=[], camB=[])    # back, empty
        events += _run(rule, bufs, 5, camA=[], camB=[7])   # someone in the Living room
    print(f"[blind past the gap] events={events}")
    assert not events and ("camA", 1) not in rule._people,         "someone held past the gap is forgotten, never a departure"
    print("[blind past the gap] PASS")


def test_area_transition_within_camera():
    zones = _Zones()
    rule = LocationRule(camera_config=_Cams(), zone_resolver=zones)
    bufs = _world()
    zones.current = "stove"
    events = _run(rule, bufs, 4, camA=[1])                 # baseline area — no event
    zones.current = "dining"
    events += _run(rule, bufs, 4, camA=[1])                # settled area change — one event
    print(f"[area move] events={events}")
    assert events == [("area_transition", "stove → dining")], \
        "exactly one debounced area_transition with the arrow detail"
    print("[area move] PASS")


if __name__ == "__main__":
    test_room_transition_fires_once()
    test_same_room_other_camera_is_silent()
    test_track_restart_is_not_a_move()
    test_several_people()
    test_arrival_after_the_gap_is_not_a_move()
    test_handover_within_one_tick()
    test_arrival_never_waits_for_a_later_departure()
    test_several_origin_rooms_is_no_move()
    test_two_from_one_room_are_two_moves()
    test_camera_going_blind_is_not_leaving()
    test_area_transition_within_camera()
    print("ALL LOCATION TESTS PASSED")
