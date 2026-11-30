#!/usr/bin/env python3
"""
Sanity check for the two camera health alarms — the checks that catch a camera
which is running perfectly and still useless.

Both exist because of HOW the real faults hid. A 4K camera pointed at its 720p
sub-stream, and a camera streaming HEVC, each report healthy on every field the
system had: running, steady fps, zero reconnects, MediaMTX path ready. Nothing
measured the resolution, and the codec was only whispered into a log — so the
AI ran on a fraction of the pixels and live view was a black screen, for weeks,
without the status surface saying a word.

Asserted here:
  * a sub-stream resolution raises a warning naming the camera and the size
  * a real main stream (1080p and up) does not
  * exactly 720p is caught — that is the common sub-stream size, not a
    borderline case to be generous about
  * H.265 is flagged as unplayable, saying so about BOTH live view and the
    recordings, and naming the fix
  * a camera with no frames or no codec yet (starting up, offline) is silent,
    never a false alarm
  * the recorder refuses a codec nobody can play back
  * and the status surface NEVER blocks on the RTSP probe that reads the codec —
    doing it inline made the health endpoint time out on the device, so
    `tools.status` said UNREACHABLE while the service was running fine

    python tests/test_camera_health_alarms.py
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

EDGE = Path(__file__).resolve().parents[1] / "edge"
sys.path.insert(0, str(EDGE))
os.chdir(EDGE)

from ingestion.camera_status import (                       # noqa: E402
    SUBSTREAM_MAX_HEIGHT, codec_warning, substream_warning,
)

FAILURES: list[str] = []


def check(label: str, cond: bool) -> None:
    print(f"  {'ok  ' if cond else 'FAIL'}  {label}")
    if not cond:
        FAILURES.append(label)


# --------------------------------------------------------------------------
print("\n1. the real bug: a C260 pointed at /stream2")
w = substream_warning("LIVING_ROOM", 1280, 720)
check("720p is flagged", w is not None)
check("the message names the camera", "LIVING_ROOM" in (w or ""))
check("the message states the actual size", "1280x720" in (w or ""))
check("the message says what to fix", "rtsp_url" in (w or ""))

# --------------------------------------------------------------------------
print("\n2. correctly configured cameras stay silent")
check("1440p main (the C220 on /stream1) is fine",
      substream_warning("LOUNGE", 2560, 1440) is None)
check("4K main (the C260 on /stream1) is fine",
      substream_warning("LIVING_ROOM", 3840, 2160) is None)
check("1080p main is fine", substream_warning("HALL", 1920, 1080) is None)

# --------------------------------------------------------------------------
print("\n3. boundary and degenerate cases")
check(f"exactly {SUBSTREAM_MAX_HEIGHT}p is caught, not excused",
      substream_warning("X", 1280, SUBSTREAM_MAX_HEIGHT) is not None)
check("one pixel above the line is accepted",
      substream_warning("X", 1280, SUBSTREAM_MAX_HEIGHT + 1) is None)
check("360p (the C220 sub-stream) is caught",
      substream_warning("X", 640, 360) is not None)
check("no frames yet -> silent, never a false alarm",
      substream_warning("X", 0, 0) is None)
check("a half-reported size -> silent",
      substream_warning("X", 1280, 0) is None)

# --------------------------------------------------------------------------
print("\n4. the codec alarm: H.265 is unplayable everywhere that matters")
w = codec_warning("LIVING_ROOM", "h265")
check("h265 is flagged", w is not None)
check("it says live view is black", "black" in (w or "").lower())
check("it says the recordings are affected too",
      "recording" in (w or "").lower())
check("it names the fix", "H.264" in (w or ""))
check("h264 is silent", codec_warning("LOUNGE", "h264") is None)
check("an unknown codec is flagged rather than assumed fine",
      codec_warning("X", "vp9") is not None)
check("no codec reported yet -> silent, never a false alarm",
      codec_warning("X", None) is None)

# --------------------------------------------------------------------------
print("\n5. the recorder keeps H.264 and H.265, refuses a codec nobody can play back")
# H.265 plays on a PC (the owner's choice for the C260's 4K, 2026-11-30); an
# MJPEG or unknown stream would be disk burnt on footage nobody can open.
from types import SimpleNamespace as _NS                     # noqa: E402

import recording.controller as rc                            # noqa: E402
from recording.controller import RecordingController         # noqa: E402

ctrl = RecordingController.__new__(RecordingController)
ctrl._codec_seen = {}
ctrl._cameras = _NS(get_by_id=lambda cid: _NS(camera_id=cid),
                    get_all=lambda: [_NS(camera_id="LOUNGE"), _NS(camera_id="LIVING_ROOM")])
live_codec = {"LOUNGE": "h264", "LIVING_ROOM": "h265", "STARTING": None, "OLD": "mjpeg"}
rc.record_source_codec = lambda cam: live_codec[cam.camera_id]

check("an h264 camera records", ctrl._recordable("LOUNGE") is True)
check("an h265 camera records (played on a PC)", ctrl._recordable("LIVING_ROOM") is True)
check("an mjpeg camera is refused", ctrl._recordable("OLD") is False)
check("a camera whose path is not ready yet is NOT withheld",
      ctrl._recordable("STARTING") is True)

calls = []
rc.record_source_codec = lambda cam: (calls.append(cam.camera_id), live_codec[cam.camera_id])[1]
ctrl._recordable("LOUNGE"); ctrl._recordable("LOUNGE")
check("the answer is cached, not re-asked every tick", calls == [])

ctrl._codec_seen["OLD"] = (0.0, False)              # stale -> forces a recheck
live_codec["OLD"] = "h264"
check("a camera fixed at the camera end recovers with no restart",
      ctrl._recordable("OLD") is True)

# The codec judged is the RECORDED stream's: the C260 is viewed in 720p H.264
# and recorded from its 4K H.265 (the AI's own path); one camera, one stream.
import livestream.mediamtx_client as _mtx                     # noqa: E402
_probed, _negotiated = [], []
_saved = _mtx.path_codec, _mtx.source_state
_mtx.path_codec = lambda cid: (_probed.append(cid), "h264")[1]
_mtx.source_state = lambda name: (_negotiated.append(name), (True, "h265"))[1]
two = _NS(camera_id="LIVING_ROOM", ai_rtsp_url="rtsp://cam/stream1")
one = _NS(camera_id="LOUNGE", ai_rtsp_url="")
check("two streams: the recorded 4K path's codec, not the live view's",
      _mtx.record_source_codec(two) == "h265" and _negotiated == [_mtx.record_source_name(two)]
      and not _probed)
check("one stream: the live path's probed codec",
      _mtx.record_source_codec(one) == "h264" and _probed == ["LOUNGE"])
_mtx.path_codec, _mtx.source_state = _saved

print("\n5b. recording follows people, whatever the AI switch says")
# The switch stops the AI, never the recordings (owner, 2026-11-30): the
# detector keeps feeding the recorder's own copy, so the recorder needs — and
# has — no switch logic of its own. Nobody in view: nothing is recorded.
import datetime as _dt                                       # noqa: E402
from config.settings import settings as _settings            # noqa: E402

check("the recorder has no AI-switch logic of its own",
      not hasattr(rc, "ai_switch") and not hasattr(RecordingController, "_record_all"))
flips = []
ctrl._recording, ctrl._last_person, ctrl._qual_polls = {}, {}, {}
ctrl._set = lambda cam, on: (flips.append((cam, on)), ctrl._recording.__setitem__(cam, on))
ctrl._proof = _NS(capture=lambda *a: None, sweep=lambda: None)
ctrl._detections = _NS(get_all=lambda: {})                  # nobody seen
for _ in range(6):
    ctrl._tick()
check("nobody in view: no camera records", flips == [])
person = _NS(camera_id="LOUNGE", frame_w=2560, frame_h=1440,
             timestamp=rc.clock.now(),
             detections=[_NS(bbox=_NS(area=0.2 * 2560 * 1440))])
ctrl._detections = _NS(get_all=lambda: {"LOUNGE": person})
for _ in range(max(1, _settings.record_start_confirm_polls)):
    person.timestamp = rc.clock.now()
    ctrl._tick()
check("a person in view: that camera records, the other does not",
      flips == [("LOUNGE", True)])
person.timestamp = rc.clock.now() - _dt.timedelta(seconds=60)   # gone, a minute ago
for _ in range(max(1, _settings.record_start_window_polls)):
    ctrl._tick()                                   # the presence window empties
check("gone: still recording through the post-roll", ctrl._recording.get("LOUNGE") is True)
ctrl._last_person["LOUNGE"] -= _settings.record_post_roll_secs + 1
ctrl._tick()
check("gone past the post-roll: it stops", flips[-1] == ("LOUNGE", False))

# --------------------------------------------------------------------------
print("\n6. the status surface never blocks on an RTSP probe")
# /system/status reads each camera's real codec, and reading it means ffprobe,
# which opens an RTSP session and can take seconds. Doing that inline once per
# camera made the health endpoint slower than its own client timeout — so
# `tools.status` reported the service UNREACHABLE while it was running fine,
# precisely when somebody was trying to diagnose the device.
import time                                                  # noqa: E402
import livestream.mediamtx_client as mtx                     # noqa: E402

probes = []
def slow_ffprobe(url, timeout_secs=8.0):
    probes.append(url)
    time.sleep(1.0)                       # stands in for a real RTSP handshake
    return {"codec": "h265", "profile": "Main", "width": 2560, "height": 1440}

mtx.observe_stream = slow_ffprobe
mtx.local_rtsp_url = lambda cid: f"rtsp://127.0.0.1:8554/{cid}"
mtx._WIRE_CACHE.clear(); mtx._WIRE_INFLIGHT.clear()

t0 = time.perf_counter()
first = mtx.path_stream_info("LIVING_ROOM")
elapsed = time.perf_counter() - t0
check("returns immediately on a cold cache", elapsed < 0.2)
check("and admits it does not know yet, rather than guessing", first is None)

time.sleep(1.4)                            # the background refresh lands
check("the background probe fills the cache",
      (mtx.path_stream_info("LIVING_ROOM") or {}).get("codec") == "h265")

for _ in range(20):
    mtx.path_stream_info("LIVING_ROOM")
check("one probe serves every reader, not one per call", len(probes) == 1)

mtx._WIRE_CACHE.clear(); mtx._WIRE_INFLIGHT.clear()
t0 = time.perf_counter()
codec = mtx.path_codec("LOUNGE")
check("the recorder's gate MAY wait - it runs off the request path",
      codec == "h265" and (time.perf_counter() - t0) > 0.8)

# --------------------------------------------------------------------------
print()
if FAILURES:
    print(f"{len(FAILURES)} check(s) FAILED:")
    for f in FAILURES:
        print(f"  - {f}")
    sys.exit(1)
print("All camera health alarm checks passed.")
