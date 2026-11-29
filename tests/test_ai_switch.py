"""
The AI switch (common/ai_switch.py) — when the AI watches, and when it does not.

  1. It watches only while a care recipient is signed in AND the operator has
     not switched it off; it says which of the two stops it.
  2. The operator's choice is kept across a restart; a device that never made
     one is ON; a damaged file reads as ON, never as a silent OFF.
  3. The detector analyses nothing while the AI is off, and resumes when it is
     on again; the replay tool runs without an account (always on).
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
account["in"] = True

print("\n2. kept across a restart; never a silent OFF")
check("the choice survives a restart (re-read from the file)", not fresh()["running"])
ai_switch.set_operator(True)
check("switched on again", fresh()["running"])
(Path(settings.data_dir) / ai_switch.FILE).write_text("{not json", encoding="utf-8")
check("a damaged file reads as ON", fresh()["running"])
(Path(settings.data_dir) / ai_switch.FILE).unlink()

print("\n3. the detector analyses nothing while the AI is off")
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
check("off: not one frame analysed", not calls, f"{len(calls)} calls")
gate["on"] = True
time.sleep(0.8)
check("on again: analysing", len(calls) > 3, f"{len(calls)} calls")
runner._running = False
worker.join(2)
check("the live detector follows the switch by default",
      DetectionRunner(frame_buffer=None, detection_buffer=None)._gate is ai_switch.running)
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
