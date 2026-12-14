"""
SYSTEM problems (rules/system_rule.py, plan 1E) — the device says when it
can no longer see.

  1. A healthy camera raises nothing.
  2. A camera with no picture raises ONE system_alert after system_blind_secs,
     never a second, and ONE system_restored when the picture is back.
  3. A blank / covered picture (black, flat grey) is the same.
  4. An AI that stops analysing while the cameras deliver raises one; a switched
     off AI is not "stalled", and switching off mid-stall is not "analysing
     again".
  5. The texts; system_alerts_enabled off = nothing; never sent to the app
     server, only written to the service log and logs/system.jsonl.

Run:  PYTHONPATH=edge python tests/test_system_rule.py
"""
import sys
import time
from datetime import timedelta
from types import SimpleNamespace

import cv2
import numpy as np

from config.settings import settings
import tempfile                                       # noqa: E402
settings.data_dir = tempfile.mkdtemp(prefix="ceravis-system-")

settings.system_blind_secs = 0.3                     # test scale

from alerts.alert_format import describe              # noqa: E402
from common import ai_switch, clock                   # noqa: E402
from detection.detection_buffer import DetectionBuffer  # noqa: E402
from detection.detection_schema import DetectionResult  # noqa: E402
from ingestion.frame_buffer import FrameBuffer        # noqa: E402
from rules import system_rule                          # noqa: E402
from rules.system_rule import SystemRule              # noqa: E402

failures: list[str] = []


def check(label: str, ok: bool, detail: str = "") -> None:
    print(f"  {'ok  ' if ok else 'FAIL'}  {label}{('  — ' + detail) if detail else ''}")
    if not ok:
        failures.append(label)


class _Cams:
    def get_enabled(self):
        return [SimpleNamespace(camera_id="LOUNGE")]

    def get_by_id(self, cid):
        return SimpleNamespace(room_name="Lounge") if cid == "LOUNGE" else None


RNG = np.random.default_rng(3)


def room() -> np.ndarray:
    """A real picture: blocks of colour (judgeable)."""
    f = np.zeros((360, 640, 3), np.uint8)
    for i in range(8):
        for j in range(4):
            f[j * 90:(j + 1) * 90, i * 80:(i + 1) * 80] = RNG.integers(40, 220, 3)
    return f


ai = {"on": True}
system_rule.ai_switch.running = lambda: ai["on"]
system_rule._MEASURE_EVERY_SECS = 0.0                 # judge every tick in the test


def world():
    frames, dets = FrameBuffer(), DetectionBuffer()
    return SimpleNamespace(frames=frames, detections=dets), frames, dets


def feed(frames, dets, picture=None, *, frame_age=0.0, analysis_age=0.0, fid=[0]):
    fid[0] += 1
    now = clock.now()
    if picture is not None:
        frames.update("LOUNGE", picture, fid[0], now - timedelta(seconds=frame_age), 15.0)
    dets.update(DetectionResult(camera_id="LOUNGE", frame_id=fid[0],
                                timestamp=now - timedelta(seconds=analysis_age),
                                detections=[]))


def run(rule, ctx, secs, step):
    out, t0 = [], time.monotonic()
    while time.monotonic() - t0 < secs:
        step()
        out += rule.evaluate(ctx)
        time.sleep(0.05)
    return out


print("1. a healthy camera raises nothing")
ctx, frames, dets = world()
rule = SystemRule(camera_config=_Cams())
ev = run(rule, ctx, 0.8, lambda: feed(frames, dets, room()))
check("nothing", not ev, str([e.event_type for e in ev]))

print("\n2. no picture: one alert, then one restored")
ev = run(rule, ctx, 0.8, lambda: feed(frames, dets, room(), frame_age=60))
kinds = [e.event_type for e in ev]
check("ONE system_alert after the blind time", kinds == ["system_alert"], str(kinds))
check("it names the camera's room", "the Lounge camera sends no picture" in ev[0].detail, ev[0].detail)
ev = run(rule, ctx, 0.5, lambda: feed(frames, dets, room()))
check("ONE system_restored when the picture is back",
      [e.event_type for e in ev] == ["system_restored"]
      and "picture is back" in ev[0].detail, str([(e.event_type, e.detail) for e in ev]))

print("\n3. a blank or covered picture")
for label, pic in (("black", np.zeros((360, 640, 3), np.uint8)),
                   ("flat grey", np.full((360, 640, 3), 128, np.uint8))):
    ev = run(rule, ctx, 0.8, lambda: feed(frames, dets, pic))
    check(f"{label}: one alert", [e.event_type for e in ev] == ["system_alert"]
          and "blank or covered" in ev[0].detail, str([e.detail for e in ev]))
    ev = run(rule, ctx, 0.4, lambda: feed(frames, dets, room()))
    check(f"{label}: restored", [e.event_type for e in ev] == ["system_restored"])
ir = cv2.cvtColor(cv2.cvtColor(room(), cv2.COLOR_BGR2GRAY), cv2.COLOR_GRAY2BGR)
ev = run(rule, ctx, 0.8, lambda: feed(frames, dets, ir))
check("an infrared (black-and-white) picture is NOT blank", not ev, str([e.detail for e in ev]))

print("\n4. the AI stops analysing")
ev = run(rule, ctx, 0.8, lambda: feed(frames, dets, room(), analysis_age=120))
check("one alert", [e.event_type for e in ev] == ["system_alert"]
      and "AI has stopped analysing" in ev[0].detail and ev[0].camera_id == "",
      str([e.detail for e in ev]))
ai["on"] = False
ev = run(rule, ctx, 0.5, lambda: feed(frames, dets, room(), analysis_age=120))
check("switched off mid-stall: not 'analysing again'", not ev, str([e.detail for e in ev]))
ev = run(rule, ctx, 0.5, lambda: feed(frames, dets, room()))
check("... nor while it stays off", not ev)
ai["on"] = True
ev = run(rule, ctx, 0.5, lambda: feed(frames, dets, room()))
check("on and analysing: restored", [e.event_type for e in ev] == ["system_restored"])
ai["on"] = False
rule2 = SystemRule(camera_config=_Cams())
ev = run(rule2, ctx, 0.8, lambda: feed(frames, dets, room(), analysis_age=120))
check("a switched-off AI is never 'stalled'", not ev, str([e.detail for e in ev]))
ai["on"] = True

print("\n5. texts, the master switch, the app server")
line = describe(SimpleNamespace(event_type="system_alert", title="System problem",
                                room_name="", zone_name=None, co_present=None,
                                detail="the Lounge camera sends no picture",
                                duration_secs=65.0, timestamp=clock.now_iso()))
check("the text", line.startswith("System problem: the Lounge camera sends no picture (for 1 min)"), line)
from events.event_enricher import EventEnricher        # noqa: E402
check("never '· N other people in view': the event is not about a person",
      EventEnricher.__new__(EventEnricher)._co_present(
          SimpleNamespace(camera_id="LOUNGE", track_id=None), SimpleNamespace(
              tracks=True, fresh_tracks=lambda now: {"LOUNGE": SimpleNamespace(
                  tracks=[SimpleNamespace(track_id=1)])},
              is_person=lambda c, t: True)) is None)
settings.system_alerts_enabled = False
rule3 = SystemRule(camera_config=_Cams())
ev = run(rule3, ctx, 0.6, lambda: feed(frames, dets, room(), frame_age=60))
check("system_alerts_enabled off: nothing at all", not ev)
settings.system_alerts_enabled = True
import json as _json                                   # noqa: E402
from alerts import cloud_alert_publisher as _pub      # noqa: E402
check("never sent to the app server: no setting, no alert type, not in the sent lists",
      not hasattr(settings, "system_alerts_to_cloud") and "system_alert" not in _pub._ALERT_TYPE
      and "system_alert" not in settings.cloud_alert_event_types
      and "system_alert" not in settings.cloud_snapshot_event_types)
_lines = [_json.loads(x) for x in (settings.data_path / "logs" / system_rule.LOG_NAME)
          .read_text(encoding="utf-8").splitlines()]
check("every problem and its end is written to logs/system.jsonl",
      _lines and {x["state"] for x in _lines} == {"problem", "restored"}
      and all(x["text"] and x["ts"] for x in _lines), str(_lines[:2]))
from api import log_routes                             # noqa: E402
check("...and read by GET /api/v1/logs/system (the bench monitor)",
      "system" in log_routes._FILES)
from rules.rule_engine import RuleEngine               # noqa: E402
eng = RuleEngine.__new__(RuleEngine)
RuleEngine.__init__(eng, SimpleNamespace(), bus=SimpleNamespace())
check("the rule runs in the engine", any(isinstance(r, SystemRule) for r in eng._rules))

if failures:
    print(f"\n{len(failures)} FAILED: " + "; ".join(failures))
    sys.exit(1)
print("\nAll system-rule checks passed.")
