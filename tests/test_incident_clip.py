#!/usr/bin/env python3
"""
A fall's clip (recording/incident_clip) — the WHOLE recorded pieces around the
fall (15 s before and 15 s after it, never cut: about 30-45 s), built as soon
as that footage is on disk (owner, 2026-12-14).

  1. the pieces: every piece overlapping [at - 15 s, at + 15 s], whole, in
     order, joined with stream copy — no seek, no cut, no re-encode;
  2. the wait: until the footage reaches at + 15 s (plus the flush margin),
     not a fixed post-roll + segment; it gives up one segment and 5 s later
     and the clip is made of what there is.

ffmpeg and the clock are stood in for.

    python tests/test_incident_clip.py
"""
from __future__ import annotations

import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "edge"))

from config.settings import settings                                    # noqa: E402
settings.data_dir = tempfile.mkdtemp(prefix="ceravis-clip-")

from recording import incident_clip                                     # noqa: E402

FAILURES: list[str] = []


def check(label: str, ok: bool, detail: str = "") -> None:
    print(f"  {'ok  ' if ok else 'FAIL'}  {label}{('  — ' + detail) if detail else ''}")
    if not ok:
        FAILURES.append(label)


T0 = datetime(2026, 12, 14, 22, 0, 0).astimezone()
PIECES: list = []


def piece(start_s: float, secs: float):
    return SimpleNamespace(start=T0 + timedelta(seconds=start_s),
                           end=T0 + timedelta(seconds=start_s + secs),
                           file=Path(f"/rec/{start_s:g}.ts"))


incident_clip.segments = lambda rec_path: list(PIECES)
incident_clip.ffmpeg_available = lambda: True
RUNS: list = []


def fake_run(cmd, **kw):
    listing = Path(cmd[cmd.index("-i") + 1]).read_text(encoding="utf-8")
    RUNS.append({"cmd": cmd, "pieces": [line[6:-1] for line in listing.splitlines()]})
    Path(cmd[-1]).write_bytes(b"mp4")
    return SimpleNamespace(returncode=0)


incident_clip.subprocess = SimpleNamespace(run=fake_run, SubprocessError=Exception)


def joined(run) -> list[str]:
    """The pieces the clip was joined from, in order."""
    return run["pieces"]


# ---------------------------------------------------------------------------
print("1. the pieces: 15 s before and 15 s after the fall, whole")
PIECES[:] = [piece(0, 15.8), piece(15.8, 16.0), piece(31.8, 15.6), piece(47.4, 15.0)]
at = T0 + timedelta(seconds=25)                      # window 10 s .. 40 s
clip = incident_clip.build_incident_clip("LOUNGE", at, 15, 15)
run = RUNS[-1]
check("a clip is made", clip == b"mp4")
check("the three pieces that touch the window, whole and in order (0-47.4 s: 47 s)",
      joined(run) == ["/rec/0.ts", "/rec/15.8.ts", "/rec/31.8.ts"], str(joined(run)))
check("no seek, no cut, stream copy (no re-encode)",
      not {"-ss", "-t", "-to"} & set(run["cmd"])
      and run["cmd"][run["cmd"].index("-c") + 1] == "copy")

at = T0 + timedelta(seconds=30.8)                    # window 15.8 s .. 45.8 s
incident_clip.build_incident_clip("LOUNGE", at, 15, 15)
check("a window on piece borders: two pieces (31.6 s)",
      joined(RUNS[-1]) == ["/rec/15.8.ts", "/rec/31.8.ts"], str(joined(RUNS[-1])))

PIECES[:] = [piece(20, 15.0), piece(35, 15.0)]       # recording began 5 s before the fall
at = T0 + timedelta(seconds=25)
incident_clip.build_incident_clip("LOUNGE", at, 15, 15)
check("recording began after at - 15 s: the pieces there are, from the first",
      joined(RUNS[-1]) == ["/rec/20.ts", "/rec/35.ts"], str(joined(RUNS[-1])))

PIECES[:] = []
check("no footage: no clip", incident_clip.build_incident_clip("LOUNGE", at, 15, 15) is None)

# ---------------------------------------------------------------------------
print("\n2. the wait: as soon as the footage reaches at + 15 s")
now = {"t": at + timedelta(seconds=2)}               # the alert went 2 s after the fall
incident_clip.clock = SimpleNamespace(now=lambda: now["t"])
slept: list = []


def sleep(secs):
    slept.append(round(secs, 3))
    now["t"] += timedelta(seconds=secs)
    # the recorder writes as time passes
    PIECES[:] = [piece(0, min((now["t"] - T0).total_seconds(), 60.0))]


PIECES[:] = [piece(0, 27)]
ok = incident_clip.wait_for_footage("LOUNGE", at, 15, sleep=sleep)
waited = (now["t"] - at).total_seconds()
check("ready: True", ok)
check(f"the clip goes about 16.5 s after the fall (13 s + the 1.5 s flush margin "
      f"after the alert), not 32 s ({waited:.1f} s)", 16.0 <= waited <= 17.5, str(slept))

PIECES[:] = [piece(0, 20)]                           # recording stopped 5 s after the fall
now["t"] = at + timedelta(seconds=2)


def sleep_stopped(secs):
    slept.append(secs)
    now["t"] += timedelta(seconds=secs)


ok = incident_clip.wait_for_footage("LOUNGE", at, 15, sleep=sleep_stopped)
waited = (now["t"] - at).total_seconds()
check(f"footage that never reaches at + 15 s: gives up one segment + 5 s later "
      f"({waited:.0f} s) and the clip is made of what there is",
      not ok and 15 + settings.record_segment_secs + 5 <= waited
      <= 15 + settings.record_segment_secs + 6.5)

print()
if FAILURES:
    print(f"{len(FAILURES)} check(s) FAILED:")
    for f in FAILURES:
        print(f"  - {f}")
    sys.exit(1)
print("All incident-clip checks passed.")
