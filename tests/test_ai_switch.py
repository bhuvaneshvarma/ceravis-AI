"""
The AI switch (common/ai_switch.py) — when the AI watches, and when it does not.

  1. It watches only while a care recipient is signed in AND the operator has
     not switched it off; it says which of the two stops it.
  2. The operator's choice is kept across a restart; a device that never made
     one is ON; a damaged file reads as ON, never as a silent OFF.
  3. Switched off, the detector feeds the recorder alone — recordings keep
     following people (owner, 2026-11-30); with nobody signed in it analyses
     nothing; on again, the AI's chain is fed again; the replay tool runs
     without an account (always on).
  4. The API answers and sets it.

Run:  PYTHONPATH=edge python tests/test_ai_switch.py
"""
import os
import sys
import tempfile
import threading
import time
from pathlib import Path

from config.settings import settings

settings.data_dir = os.environ.get("DATA_DIR") or tempfile.mkdtemp(prefix="ai-switch-")

from common import ai_switch                                  # noqa: E402

failures: list[str] = []


def check(label: str, ok: bool, detail: str = "") -> None:
    print(f"  {'ok  ' if ok else 'FAIL'}  {label}{('  — ' + detail) if detail else ''}")
    if not ok:
        failures.append(label)


account = {"in": True}
ai_switch.signed_in = lambda: account["in"]       # the account file is not under test


def fresh() -> dict:
    ai_switch._cache = None                       # as after the 1 s cache, or a restart
    return ai_switch.state()


print("1. both conditions, and the reason")
(Path(settings.data_dir) / ai_switch.FILE).unlink(missing_ok=True)
st = fresh()
check("signed in, never switched: ON", st["running"] and st["operator_on"] and st["reason"] is None)
account["in"] = False
st = fresh()
check("nobody signed in: OFF, saying so",
      not st["running"] and st["reason"] == ai_switch.NO_ACCOUNT)
account["in"] = True
st = ai_switch.set_operator(False)
check("switched off: OFF at once, saying so",
      not st["running"] and st["reason"] == ai_switch.SWITCHED_OFF and st["changed_at"])
account["in"] = False
check("both: the account is named first", fresh()["reason"] == ai_switch.NO_ACCOUNT)
check("nobody signed in: recording looks for nobody either", not ai_switch.recording())
account["in"] = True
fresh()
check("switched off, signed in: recording still looks for people", ai_switch.recording())

print("\n2. kept across a restart; never a silent OFF")
check("the choice survives a restart (re-read from the file)", not fresh()["running"])
ai_switch.set_operator(True)
check("switched on again", fresh()["running"])
(Path(settings.data_dir) / ai_switch.FILE).write_text("{not json", encoding="utf-8")
check("a damaged file reads as ON", fresh()["running"])
(Path(settings.data_dir) / ai_switch.FILE).unlink()

print("\n3. switched off, the detector feeds the recorder alone")
from types import SimpleNamespace as NS                       # noqa: E402

from detection.detection_buffer import DetectionBuffer        # noqa: E402
from detection.detection_runner import DetectionRunner        # noqa: E402

calls = []
gate = {"on": False}
runner = DetectionRunner(frame_buffer=None, detection_buffer=None,
                         gate=lambda: gate["on"])
runner._process_all_frames = lambda: calls.append(1) or 0.01
runner._running = True
worker = threading.Thread(target=runner._run, daemon=True)
worker.start()
time.sleep(0.6)
check("off, no recorder: not one frame analysed", not calls, f"{len(calls)} calls")
gate["on"] = True
time.sleep(0.8)
check("on again: analysing", len(calls) > 3, f"{len(calls)} calls")
runner._running = False
worker.join(2)

# The live wiring: the AI's buffer and the recorder's own copy.
ai_buf, rec_buf = DetectionBuffer(), DetectionBuffer()
rec_gate = {"on": True}
calls.clear()
seen = []
runner = DetectionRunner(frame_buffer=None, detection_buffer=ai_buf, gate=lambda: gate["on"],
                         presence_buffer=rec_buf, presence_gate=lambda: rec_gate["on"])
runner._process_all_frames = lambda: calls.append(1) or seen.append(runner._watching) or 0.01
runner._running = True
gate["on"] = False
worker = threading.Thread(target=runner._run, daemon=True)
worker.start()
time.sleep(0.6)
check("switched off, signed in: the detector keeps running (for the recorder)",
      len(calls) > 3, f"{len(calls)} calls")
check("... and that pass does not feed the AI's chain", seen and not any(seen))
rec_gate["on"] = False
time.sleep(0.6)
calls.clear()
time.sleep(0.6)
check("nobody signed in: not one frame analysed", not calls, f"{len(calls)} calls")
runner._running = False
worker.join(2)


def one_result(cam: str):
    """One detection pass on one camera, through the runner's own path."""
    result = NS(camera_id=cam, detections=[object()])
    runner._detector = NS(detect_batch=lambda frames: [result])
    runner._drop_excluded = lambda r: r
    runner._detect_group([NS(image=None, camera_id=cam, frame_id=1, timestamp=None)])
    return result


runner._watching = False
r = one_result("LOUNGE")
check("AI off: the recorder gets the person", rec_buf.get("LOUNGE") is r)
check("AI off: tracking, pose and the rules get nothing", ai_buf.get("LOUNGE") is None)
runner._watching = True
r = one_result("LIVING_ROOM")
check("AI on: both get it", rec_buf.get("LIVING_ROOM") is r and ai_buf.get("LIVING_ROOM") is r)

default = DetectionRunner(frame_buffer=None, detection_buffer=None)
check("the live detector follows the switch by default", default._gate is ai_switch.running)
check("... and recording follows the sign-in by default",
      default._presence_gate is ai_switch.recording)
pipeline = (Path(__file__).resolve().parents[1] / "edge/bootstrap/pipeline.py").read_text(encoding="utf-8")
check("the service gives the recorder its own copy",
      "presence_buffer=presence_buffer" in pipeline
      and "RecordingController(\n                presence_buffer" in pipeline)
src = (Path(__file__).resolve().parents[1] / "edge/tools/replay.py").read_text(encoding="utf-8")
check("the replay tool runs without an account (always on)", "gate=lambda: True" in src)

print("\n4. the API")
from api.ai_routes import SwitchBody, ai_switch_set, ai_switch_state   # noqa: E402

check("PUT off", ai_switch_set(SwitchBody(on=False))["running"] is False)
ai_switch._cache = None
check("GET says off", ai_switch_state()["reason"] == ai_switch.SWITCHED_OFF)
check("PUT on", ai_switch_set(SwitchBody(on=True))["running"] is True)

if failures:
    print(f"\n{len(failures)} FAILED: " + "; ".join(failures))
    sys.exit(1)
print("\nAll AI-switch checks passed.")
