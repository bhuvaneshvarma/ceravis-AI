#!/usr/bin/env python3
"""
A snapshot of a past instant (recording/snapshot.archive_snapshot).

The index times a 5 s file by the clock (until the next one starts, or its last
write); the video inside can stop short of that, jump while the camera drops,
or still be being written (bench, 2026-12-08: 11 of 30 LIVING ROOM and 8 of 30
LOUNGE files). An instant in such a hole used to come back as 404 "no footage"
carrying ffmpeg's warnings. Now:

  1. a frame at the instant: that frame, its time = the instant;
  2. a hole: the nearest real frame (this file's last, or the next file's
     first) at most 2 s away, with ITS time (the route's deltaMs);
  3. nothing near: 404 "no picture recorded at that instant";
  4. nothing recorded: "no footage recorded at that instant";
  5. never ffmpeg's text in the answer; no ffmpeg: a fixed sentence.

ffmpeg and ffprobe are stood in for (a file = seconds of video it holds).

    python tests/test_archive_snapshot.py
"""
from __future__ import annotations

import subprocess
import sys
import tempfile
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "edge"))
import os                                                              # noqa: E402
os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="ceravis-archsnap-"))

from recording import snapshot                                         # noqa: E402
from recording.index import Segment                                    # noqa: E402

FAILURES: list[str] = []


def check(label: str, ok: bool, detail: str = "") -> None:
    print(f"  {'ok  ' if ok else 'FAIL'}  {label}{('  — ' + detail) if detail else ''}")
    if not ok:
        FAILURES.append(label)


T0 = datetime(2026, 12, 8, 15, 24, 47).astimezone()
VIDEO: dict[str, float] = {}        # file name -> seconds of video it really holds
SEGS: list[Segment] = []
NOISE = b"[h264 @ 0xaaaaf8bd0fe0] SEI type 764 size 272 truncated at 256"
ffmpeg_missing = False
asked: list[tuple[str, float]] = []


def segment(name: str, start_s: float, claimed: float, video: float) -> Segment:
    VIDEO[name] = video
    return Segment(T0 + timedelta(seconds=start_s), claimed, Path(name), False, 0.0)


def fake_run(cmd, **kw):
    """ffprobe: the seconds a file holds. ffmpeg: one 'frame' when the offset
    lies inside them, else nothing (exit 0) and the camera's warnings."""
    if ffmpeg_missing:
        raise FileNotFoundError(cmd[0])
    name = cmd[cmd.index("-i") + 1] if "-i" in cmd else cmd[-1]
    if "ffprobe" in cmd[0]:
        return SimpleNamespace(returncode=0, stdout=f"{VIDEO[name]:.6f}\n", stderr="")
    off = float(cmd[cmd.index("-ss") + 1])
    asked.append((name, off))
    if off <= VIDEO[name] - 0.04:
        return SimpleNamespace(returncode=0, stdout=b"\xff\xd8" + f"{name}@{off:.3f}".encode(), stderr=NOISE)
    return SimpleNamespace(returncode=0, stdout=b"", stderr=NOISE)


snapshot.subprocess.run = fake_run
snapshot.recording_index.segments = lambda path: SEGS
snapshot.record_path_name = lambda camera: "LIVING_ROOM-aac"
snapshot._jpeg_dims = lambda jpeg: (3840, 2160)
CAM = SimpleNamespace(camera_id="LIVING_ROOM", camera_name="LIVING ROOM")


def shot(at_s: float):
    """(Snap, None) or (None, the refusal's sentence) for T0 + at_s."""
    asked.clear()
    try:
        return snapshot.archive_snapshot(CAM, T0 + timedelta(seconds=at_s)), None
    except snapshot.SnapshotError as exc:
        return None, str(exc)


def secs(snap) -> float:
    return round((snap.time - T0).total_seconds(), 3)


# The bench's shape: files given 7.0 s by the clock, holding 6.0 s of video.
SEGS[:] = [segment("a.ts", 0.0, 7.0, 6.0), segment("b.ts", 7.0, 7.0, 6.0),
           segment("c.ts", 20.0, 5.0, 0.04)]          # c: the newest, still being written

print("\n1. a frame at the instant")
s, why = shot(3.0)
check("an instant inside the video: that frame, its time = the instant (exact match)",
      s is not None and s.jpeg.endswith(b"a.ts@3.000") and secs(s) == 3.0 and s.source == "recording",
      str(why))
check("...one ffmpeg call, nothing probed", len(asked) == 1)

print("\n2. a hole at the end of a file: the nearest real frame, with its own time")
s, why = shot(6.2)
check("6.2 s (video ends 6.0): this file's last frame, at 5.8 s (0.4 s off)",
      s is not None and s.jpeg.startswith(b"\xff\xd8") and s.jpeg.endswith(b"a.ts@5.800") and secs(s) == 5.8,
      f"{why or s.jpeg}")
s, why = shot(6.7)
check("6.7 s: the next file's first frame, at 7.0 s (0.3 s off — nearer than 5.8)",
      s is not None and s.jpeg.endswith(b"b.ts@0.000") and secs(s) == 7.0, f"{why or s.jpeg}")
s, why = shot(13.5)
check("13.5 s (the second file's hole, nothing after within 2 s): its last frame, 12.8 s",
      s is not None and s.jpeg.endswith(b"b.ts@5.800") and secs(s) == 12.8, f"{why or s.jpeg}")

print("\n3. the newest file, still being written (given 5 s, holding one frame)")
s, why = shot(21.5)
check("1.5 s into it: its one frame, at its start (1.5 s off)",
      s is not None and s.jpeg.endswith(b"c.ts@0.000") and secs(s) == 20.0, f"{why or s.jpeg}")
s, why = shot(23.0)
check("3 s into it: nothing within 2 s -> 'no picture recorded at that instant'",
      s is None and why == snapshot.NO_PICTURE, str(why))

print("\n4. nothing recorded")
s, why = shot(16.0)
check("between runs: 'no footage recorded at that instant'",
      s is None and why == snapshot.NO_FOOTAGE == "no footage recorded at that instant", str(why))

print("\n5. never ffmpeg's text")
check("the refusals are fixed sentences, no decoder words",
      all("h264" not in t and "SEI" not in t for t in (snapshot.NO_PICTURE, snapshot.NO_FOOTAGE,
                                                       snapshot.NO_FFMPEG)))
ffmpeg_missing = True
s, why = shot(3.0)
ffmpeg_missing = False
check("ffmpeg missing: 'archive snapshots are not available on this device'",
      s is None and why == snapshot.NO_FFMPEG, str(why))


def timeout_run(cmd, **kw):
    raise subprocess.TimeoutExpired(cmd, 20)


snapshot.subprocess.run = timeout_run
s, why = shot(3.0)
snapshot.subprocess.run = fake_run
check("ffmpeg timing out: 'no picture recorded at that instant', not its error text",
      s is None and why == snapshot.NO_PICTURE, str(why))

print()
if FAILURES:
    print(f"{len(FAILURES)} check(s) FAILED:")
    for f in FAILURES:
        print(f"  - {f}")
    sys.exit(1)
print("All archive-snapshot checks passed.")
