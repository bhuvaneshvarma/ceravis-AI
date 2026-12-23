#!/usr/bin/env python3
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import time
from pathlib import Path

EDGE = Path(__file__).resolve().parents[1] / "edge"
sys.path.insert(0, str(EDGE))
os.chdir(EDGE)

from config.settings import settings                       # noqa: E402
from livestream import mediamtx_client as mtx              # noqa: E402
from livestream.mediamtx_supervisor import MediaMTXSupervisor  # noqa: E402
from schemas.cameras import Camera                         # noqa: E402

FAILURES: list[str] = []


def check(label: str, cond: bool) -> None:
    print(f"  {'ok  ' if cond else 'FAIL'}  {label}")
    if not cond:
        FAILURES.append(label)


def cam(room: str = "LIVING ROOM") -> Camera:
    return Camera(room_name=room, rtsp_url="rtsp://u:p@192.168.0.250:554/stream1")


print("\n1. one camera -> one stream, and recording rides on it")
c = cam()
mtx.edge_prefix = lambda: ""
check("the record source IS the live path (no second camera pull)",
      mtx.record_source_name(c) == mtx.stream_path(c.camera_id) == "LIVING_ROOM")
check("the reserved second-stream field is empty",
      getattr(c, "record_rtsp_url", "") == "")
check("and setting it changes NOTHING about what we record",
      mtx.record_source_name(
          cam_with_legacy_url := Camera(room_name="LIVING ROOM",
                                        rtsp_url=c.rtsp_url,
                                        record_rtsp_url="rtsp://old/stream2")
      ) == mtx.stream_path(cam_with_legacy_url.camera_id) == "LIVING_ROOM")
four_k = Camera(room_name="LIVING ROOM", rtsp_url=c.rtsp_url,
                ai_rtsp_url="rtsp://cam/stream1")
check("a camera with a bigger (H.265) AI stream records its H.264 live path, never the AI's",
      mtx.record_source_name(four_k) == mtx.stream_path(four_k.camera_id) == "LIVING_ROOM"
      and mtx.ai_path_name(four_k) == "LIVING_ROOM-ai")

_real_audio = mtx.audio_transcode_active
mtx.audio_transcode_active = lambda: True
check("with AAC audio the recorded path is the slash-free <cam>-aac",
      mtx.record_path_name(c) == "LIVING_ROOM-aac")
mtx.audio_transcode_active = lambda: False
check("without ffmpeg the live path is recorded directly",
      mtx.record_path_name(c) == "LIVING_ROOM")
mtx.audio_transcode_active = _real_audio


print("\n2. the same holds on a fleet device (live path carries the edge_id)")
mtx.edge_prefix = lambda: "abc123/"
check("live path is prefixed for frp routing",
      mtx.stream_path("LIVING_ROOM") == "abc123/LIVING_ROOM")
mtx.audio_transcode_active = lambda: True
check("the RECORDED path stays slash-free (flat folders, plain record toggle)",
      mtx.record_path_name(c) == "LIVING_ROOM-aac")
check("but it is fed from the prefixed live path",
      mtx.record_source_name(c) == "abc123/LIVING_ROOM")
mtx.audio_transcode_active = _real_audio
mtx.edge_prefix = lambda: ""


print("\n3. the generated mediamtx.yml pulls each camera exactly once")
cams = [cam("LIVING ROOM"), cam("KITCHEN")]
import livestream.mediamtx_supervisor as sup                # noqa: E402
sup.CameraConfig = lambda: type("_C", (), {"get_all": staticmethod(lambda: cams)})()
mtx.audio_transcode_active = lambda: True
sup.audio_transcode_active = lambda: True

tmp = Path(tempfile.mkdtemp(prefix="ceravis-mtx-"))
supervisor = MediaMTXSupervisor()
supervisor._config_file = tmp / "mediamtx.yml"
supervisor._write_config()
yml = supervisor._config_file.read_text(encoding="utf-8")

check("one `source:` line per camera - no second profile is dialled",
      yml.count("    source: ") == len(cams))
check("no -rec path is emitted", "-rec" not in yml)
check("each camera's AAC republish path is present",
      yml.count("    runOnInit: ") == len(cams))
check("RTSP listens on loopback only — no camera is watchable from the home network over RTSP",
      f"rtspAddress: 127.0.0.1:{settings.mediamtx_rtsp_port}" in yml
      and "rtspAddress: :" not in yml)
check("the republish pulls LOOPBACK, never the camera again",
      yml.count("-i rtsp://127.0.0.1:") == len(cams))
check("the republish copies the video (native quality, no re-encode)",
      yml.count("-c:v copy") == len(cams))
check("no speculative reader-queue tuning is emitted",
      "writeQueueSize" not in yml)
check("live is WebRTC only: no HLS server, and MediaMTX asks the app about every viewer",
      "hls: no" in yml and "hlsAddress" not in yml and "authMethod: http" in yml)
shutil.rmtree(tmp, ignore_errors=True)
mtx.audio_transcode_active = _real_audio


print("\n4. start-up pruning removes stranded footage, never live footage")
from recording.controller import RecordingController        # noqa: E402
import recording.controller as rc                           # noqa: E402

root = Path(tempfile.mkdtemp(prefix="ceravis-rec-"))
rc._record_root = lambda: root
old = time.time() - (settings.record_retention_hours + 2) * 3600

for name, mtime in (("LIVING_ROOM-aac", time.time()),
                    ("LIVING_ROOM-rec-aac", old),
                    ("KITCHEN-rec-aac", time.time()),
                    ("GONE-aac", old)):
    folder = root / name
    folder.mkdir()
    seg = folder / "2026-08-14_10-00-00-000000.ts"
    seg.write_bytes(b"x")
    os.utime(seg, (mtime, mtime))

ctrl = RecordingController.__new__(RecordingController)
ctrl._cameras = type("_C", (), {"get_all": staticmethod(lambda: [cams[0]])})()
mtx.audio_transcode_active = lambda: True
ctrl._prune_orphans()
mtx.audio_transcode_active = _real_audio

check("the folder the camera writes to is kept",
      (root / "LIVING_ROOM-aac").is_dir())
check("the previous release's sub-stream folder is reclaimed",
      not (root / "LIVING_ROOM-rec-aac").exists())
check("a removed camera's aged-out footage is reclaimed",
      not (root / "GONE-aac").exists())
check("an orphan still INSIDE the retention window is left alone",
      (root / "KITCHEN-rec-aac").is_dir())
shutil.rmtree(root, ignore_errors=True)


print("\n5. pruning never eats a NESTED live tree (the no-ffmpeg fleet path)")
root = Path(tempfile.mkdtemp(prefix="ceravis-rec2-"))
rc._record_root = lambda: root
mtx.edge_prefix = lambda: "abc123/"
mtx.audio_transcode_active = lambda: False

nested = root / "abc123" / "LIVING_ROOM"
nested.mkdir(parents=True)
seg = nested / "2026-08-14_10-00-00-000000.ts"
seg.write_bytes(b"x")
stale_tree = root / "oldedge999" / "LIVING_ROOM"
stale_tree.mkdir(parents=True)
old_seg = stale_tree / "2026-08-14_10-00-00-000000.ts"
old_seg.write_bytes(b"x")
os.utime(old_seg, (old, old))

ctrl._prune_orphans()
check("the parent of a live nested folder is NOT deleted", nested.is_dir())
check("its footage survives", seg.exists())
check("a stale tree from a previous edge_id is still reclaimed",
      not (root / "oldedge999").exists())

shutil.rmtree(root, ignore_errors=True)
mtx.edge_prefix = lambda: ""
mtx.audio_transcode_active = _real_audio


print()
if FAILURES:
    print(f"{len(FAILURES)} check(s) FAILED:")
    for f in FAILURES:
        print(f"  - {f}")
    sys.exit(1)
print("All media-path checks passed.")
