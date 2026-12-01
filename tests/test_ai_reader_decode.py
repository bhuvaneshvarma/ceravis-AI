#!/usr/bin/env python3
"""
The AI reader keeps up with live, gets the GPU decoder back, and says how it
decodes (the MediaMTX audit, bench 2026-12-01).

What the audit found: a reader decoding on the CPU (OpenCV FFmpeg) took 15 of
a camera's 25 frames a second and left the rest unread in its socket, so the
AI ran 21-28 s behind live until MediaMTX dropped its packets ("write queue is
full"); two GStreamer opens that never returned kept both cameras on the CPU
until a restart, and the 2-minute "get the GPU back" retry reconnected straight
back to the CPU; the per-minute "fps=15" looked healthy throughout.

  1. R1 - FFmpeg: every frame is taken off the wire and only those due are
     converted; how far behind live is read from the frames' own timestamps;
     a decoder that cannot keep up reconnects to catch up, a hiccup does not
  2. R2 - the GPU decoder first, always: only RECENT stuck GStreamer opens bar
     it (FFmpeg's never do); a GPU open that failed because the stream itself
     went away waits for the stream, not the CPU; once stuck opens age out the
     CPU goes back for the GPU (never before); too many stuck opens ask for
     ONE clean restart
  3. R3 - the decoder, the lag and the CPU time: for the bench's ui-testing
     AI monitor ONLY (owner, 2026-12-02; that page is not in git) - not in
     the camera status, not in /system/status or the health report, not in
     the per-minute line, behind the console sign-in like every call

No camera, no MediaMTX, no GPU - runs on the dev box and on the device.

    python tests/test_ai_reader_decode.py
"""
from __future__ import annotations

import logging
import os
import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
EDGE = ROOT / "edge"
sys.path.insert(0, str(EDGE))
os.chdir(EDGE)

import numpy as np                                        # noqa: E402

from ingestion import rtsp_reader as rr                   # noqa: E402
from ingestion.camera_status import CameraHealthState, CameraStatus  # noqa: E402
from ingestion.frame_buffer import FrameBuffer            # noqa: E402
from livestream import mediamtx_client as mtx             # noqa: E402
from schemas.cameras import Camera                        # noqa: E402

FAILURES: list[str] = []


def check(label: str, cond: bool, detail: str = "") -> None:
    print(f"  {'ok  ' if cond else 'FAIL'}  {label}" + (f"  [{detail}]" if detail and not cond else ""))
    if not cond:
        FAILURES.append(label)


class Logs(logging.Handler):
    """Every line the reader logs, for the checks below."""
    def __init__(self):
        super().__init__(logging.INFO)
        self.lines: list[str] = []

    def emit(self, record):
        self.lines.append(record.getMessage())

    def having(self, text: str) -> list[str]:
        return [ln for ln in self.lines if text in ln]


LOGS = Logs()
logging.getLogger("ingestion").addHandler(LOGS)
logging.getLogger("ingestion").setLevel(logging.INFO)

URL = "rtsp://127.0.0.1:8554/edgeXYZ/LIVING_ROOM-ai"
CAM = Camera(room_name="LIVING_ROOM", rtsp_url="rtsp://u:p@10.42.0.251:554/stream1")
OPENS: list[str] = []


class CamCap:
    """A camera stream as OpenCV hands it over: frame n arrives n/fps seconds
    after the open; decoding one takes `decode` seconds; POS_MSEC is the
    grabbed frame's stream time (0 for a stream without timestamps)."""

    def __init__(self, src, fps=50.0, decode=0.0, stamps=True, opened=True,
                 stall_at=None, stall=0.0, block=None):
        OPENS.append(src)
        if block is not None:
            block.wait()
        self.src, self.fps, self.decode, self.stamps = src, fps, decode, stamps
        self.opened, self.released = opened, False
        self.stall_at, self.stall = stall_at, stall
        self.t0, self.n, self.grabs, self.retrieves, self.reads = time.monotonic(), 0, 0, 0, 0

    def isOpened(self):
        return self.opened

    def get(self, prop):
        if prop == rr.cv2.CAP_PROP_POS_MSEC:
            return (self.n - 1) / self.fps * 1000.0 if self.stamps and self.n else 0.0
        return 0.0                                   # no camera rate: no decode skip

    def grab(self):
        if self.n == self.stall_at:                  # a Wi-Fi hiccup: late, then a burst
            time.sleep(self.stall)
        wait = self.t0 + self.n / self.fps - time.monotonic()
        if wait > 0:
            time.sleep(wait)
        if self.decode:
            time.sleep(self.decode)
        self.n += 1
        self.grabs += 1
        return True

    def retrieve(self):
        self.retrieves += 1
        return True, np.zeros((36, 64, 3), np.uint8)

    def read(self):
        self.reads += 1
        time.sleep(0.005)
        return True, np.zeros((36, 64, 3), np.uint8)

    def release(self):
        self.released = True


def run_reader(factory, secs, target_fps=10, production=False) -> rr.RTSPReader:
    OPENS.clear()
    rr.cv2.VideoCapture = lambda src, *a: factory(src)
    object.__setattr__(rr.settings, "is_production", production)
    reader = rr.RTSPReader(CAM, FrameBuffer(), source_url=URL, target_fps=target_fps)
    reader.start()
    time.sleep(secs)
    reader.stop()
    reader.join(2)
    return reader


real = SimpleNamespace(
    vc=rr.cv2.VideoCapture, prod=rr.settings.is_production, state=mtx.source_state,
    behind=rr._MAX_BEHIND_SECS, hold=rr._BEHIND_HOLD_SECS, sw=rr._SW_RETRY_SECS,
    recent=rr._HUNG_RECENT_SECS, timeout=rr._OPEN_TIMEOUT_SECS, kill=rr.os.kill)
RELEASE = threading.Event()                          # frees every "stuck" thread at the end


def stuck() -> threading.Thread:
    t = threading.Thread(target=RELEASE.wait, daemon=True)
    t.start()
    return t


try:
    mtx.source_state = lambda name: (True, "h264")

    # ----------------------------------------------------------------------
    print("\n1. R1 - the CPU (FFmpeg) path keeps up with live")
    lag = rr._LiveLag()
    for i in range(100):
        lag.update(100 + i * 0.04, 5 + i * 0.04)
    check("a decoder that keeps up reads 0 s behind", abs(lag.behind) < 1e-9, str(lag.behind))
    lag = rr._LiveLag()
    for i in range(100):                             # 40 ms of stream every 60 ms
        lag.update(100 + i * 0.06, i * 0.04)
    check("a decoder taking 60 ms per 40 ms frame falls behind by its shortfall",
          abs(lag.behind - 99 * 0.02) < 1e-6, str(lag.behind))
    lag = rr._LiveLag()
    for i in range(50):                              # the frames buffered during the open
        lag.update(100 + i * 0.01, i * 0.04)
    for i in range(50, 100):
        lag.update(100.49 + (i - 49) * 0.04, i * 0.04)
    check("draining the open's buffered frames, then keeping up: 0 s behind",
          lag.behind < 1e-9, str(lag.behind))
    lag = rr._LiveLag()
    for i in range(10):
        lag.update(100 + i * 0.04, 50 + i * 0.04)
    lag.update(100.44, 2.0)
    check("timestamps going back start a new timeline (no false lag)", lag.behind == 0)
    lag.update(101.0, 30.0)
    check("a jump forward starts a new timeline too", lag.behind == 0)
    lag = rr._LiveLag()
    for i in range(100):
        lag.update(100 + i * 0.5, 0.0)
    check("a stream without timestamps never reads late", lag.behind == 0)

    lag = rr._LiveLag()
    lag.behind = rr._MAX_BEHIND_SECS + 1
    check("too far behind: not at the first instant", not lag.too_far(10.0))
    check("...nor before the hold has passed",
          not lag.too_far(10.0 + rr._BEHIND_HOLD_SECS - 0.1))
    check("...only once it has held", lag.too_far(10.0 + rr._BEHIND_HOLD_SECS))
    lag.behind = 0.5
    lag.too_far(20.0)
    lag.behind = rr._MAX_BEHIND_SECS + 1
    check("a dip back under the limit restarts the hold", not lag.too_far(20.1))

    caps: list[CamCap] = []
    r = run_reader(lambda src: caps.append(CamCap(src)) or caps[-1], 1.5)
    cap = caps[0]
    span = time.monotonic() - cap.t0
    check("FFmpeg: EVERY frame is taken off the wire (50 fps camera, AI at 10)",
          cap.grabs >= 0.85 * 50 * span, f"grabs={cap.grabs} in {span:.1f}s")
    check("...only the frames due to the AI are converted",
          0 < cap.retrieves <= 10 * span + 2 and cap.reads == 0,
          f"retrieves={cap.retrieves} reads={cap.reads}")
    check("...and they are the frames the AI gets", r.frames_captured == cap.retrieves,
          f"frames={r.frames_captured} retrieves={cap.retrieves}")
    check("...nothing waits unread: never more than a frame behind",
          (r._behind or 0) < 0.1 and r.reconnect_count == 0,
          f"behind={r._behind} reconnects={r.reconnect_count}")

    rr._MAX_BEHIND_SECS, rr._BEHIND_HOLD_SECS = 0.2, 0.2
    LOGS.lines.clear()
    r = run_reader(lambda src: CamCap(src, decode=0.03), 1.6)
    check("a decoder slower than the camera reconnects to catch up",
          r.reconnect_count >= 1 and len(OPENS) >= 2 and LOGS.having("behind live"),
          f"reconnects={r.reconnect_count} opens={len(OPENS)}")
    r = run_reader(lambda src: CamCap(src, stall_at=10, stall=0.3), 1.2)
    check("a hiccup it catches up from by itself is ridden out (no reconnect)",
          r.reconnect_count == 0, f"reconnects={r.reconnect_count}")
    r = run_reader(lambda src: CamCap(src, decode=0.03, stamps=False), 1.2)
    check("no timestamps: the reader never reconnects on a lag it cannot see",
          r.reconnect_count == 0, f"reconnects={r.reconnect_count}")
    rr._MAX_BEHIND_SECS, rr._BEHIND_HOLD_SECS = real.behind, real.hold

    got: list = []
    rr.cv2.VideoCapture = lambda *a: got.append(a) or CamCap(a[0])
    rr.RTSPReader(CAM, FrameBuffer(), source_url=URL)._open("ffmpeg", None)
    args = got[0] if got else ()
    params = dict(zip(args[2][::2], args[2][1::2])) if len(args) == 3 else {}
    check("FFmpeg is named (never OpenCV's 'any backend', whose gPhoto2 crashed two "
          "readers opening at once) and opens with its own time limits",
          len(args) == 3 and args[1] == rr.cv2.CAP_FFMPEG
          and params.get(rr.cv2.CAP_PROP_OPEN_TIMEOUT_MSEC) == rr._FFMPEG_OPEN_TIMEOUT_MS
          < rr._OPEN_TIMEOUT_SECS * 1000
          and params.get(rr.cv2.CAP_PROP_READ_TIMEOUT_MSEC) == rr._FFMPEG_READ_TIMEOUT_MS
          < rr.settings.camera_stall_reconnect_secs * 1000, str(args[1:]))

    # ----------------------------------------------------------------------
    print("\n2. R2 - the GPU decoder comes back")
    object.__setattr__(rr.settings, "is_production", True)
    rr.cv2.VideoCapture = lambda src, *a: CamCap(src)
    reader = rr.RTSPReader(CAM, FrameBuffer(), source_url=URL)
    now = time.monotonic()
    reader._hung_opens = [(stuck(), now, True), (stuck(), now, True)]
    OPENS.clear()
    LOGS.lines.clear()
    reader._connect("h264")
    check(f"{rr._MAX_HUNG_OPENS} opens hung just now and still stuck: only FFmpeg is tried",
          OPENS == [URL] and reader.decoder == "ffmpeg", str(OPENS))
    check("...said once in the log", len(LOGS.having("GStreamer skipped")) == 1)
    reader._capture = None
    reader._connect("h264")
    check("...and not said again while it lasts", len(LOGS.having("GStreamer skipped")) == 1)
    reader._capture = None
    old = time.monotonic() - rr._HUNG_RECENT_SECS - 1
    reader._hung_opens = [(t, old, g) for t, _, g in reader._hung_opens]
    OPENS.clear()
    reader._connect("h264")
    check("the same opens, still stuck but no longer recent: the GPU decoder is tried first",
          bool(OPENS) and "nvv4l2decoder" in OPENS[0] and reader.decoder == "hw-gst-h264",
          str(OPENS))
    check("...and the CPU time is over", reader.cpu_decoding_secs is None)

    reader._capture = None
    rr.cv2.VideoCapture = lambda src, *a: CamCap(src, opened="nvv4l2decoder" not in src)
    reader._connect("h264")
    check("software GStreamer is the CPU too (it counts and goes back for the GPU)",
          reader.decoder == "sw-gst-h264" and reader.cpu_decoding_secs is not None)

    reader._capture = None
    reader._hung_opens = [(stuck(), now, False), (stuck(), now, False)]
    OPENS.clear()
    rr.cv2.VideoCapture = lambda src, *a: CamCap(src)
    reader._connect("h264")
    check("FFmpeg opens that hung never bar the GPU decoder",
          bool(OPENS) and "nvv4l2decoder" in OPENS[0] and reader.decoder == "hw-gst-h264",
          str(OPENS))

    reader._capture = None
    reader._hung_opens = []
    OPENS.clear()
    LOGS.lines.clear()
    rr.cv2.VideoCapture = lambda src, *a: CamCap(src, opened=False)
    mtx.source_state = lambda name: (False, None)
    gone = reader._connect("h264")
    check("the GPU open fails because the stream itself went away: no CPU open, the "
          "reader waits for the stream again",
          gone is False and len(OPENS) == 1 and "nvv4l2decoder" in OPENS[0]
          and bool(LOGS.having("not falling to the CPU")), str(OPENS))
    mtx.source_state = lambda name: (True, "h264")
    OPENS.clear()
    rr.cv2.VideoCapture = lambda src, *a: CamCap(src, opened=src == URL)
    reader._connect("h264")
    check("the GPU fails on a stream that is still live: the CPU takes over (stop-gap)",
          reader.decoder == "ffmpeg" and len(OPENS) == 3 and OPENS[-1] == URL, str(OPENS))

    kills: list = []
    rr.os.kill = lambda pid, sig: kills.append(sig)
    rr._OPEN_TIMEOUT_SECS = 0.2
    gate = threading.Event()
    rr.cv2.VideoCapture = lambda src, *a: CamCap(src, block=gate)
    pile = rr.RTSPReader(CAM, FrameBuffer(), source_url=URL)
    pile._hung_opens = [(stuck(), old, True) for _ in range(rr._MAX_STUCK_OPENS - 2)]
    pile._open("hw-gst-h264", "rtspsrc ! fake")
    check(f"{rr._MAX_STUCK_OPENS - 1} opens stuck: no restart yet", not pile._restart_asked)
    pile._open("hw-gst-h264", "rtspsrc ! fake")
    usr1 = getattr(rr.signal, "SIGUSR1", None)       # none on a Windows dev box
    check(f"{rr._MAX_STUCK_OPENS} opens stuck: ONE clean restart is asked (SIGUSR1)",
          pile._restart_asked and kills == ([usr1] if usr1 is not None else []), str(kills))
    pile._open("hw-gst-h264", "rtspsrc ! fake")
    check("...asked once", kills == ([usr1] if usr1 is not None else []), str(kills))
    gate.set()
    rr.os.kill, rr._OPEN_TIMEOUT_SECS = real.kill, real.timeout

    # On the CPU while GStreamer is barred: no reconnect "for the GPU" that can
    # only land on the CPU again (the empty 2-minute retry). Once the stuck
    # opens age out, the next retry gets the GPU back.
    rr._SW_RETRY_SECS, rr._HUNG_RECENT_SECS = 0.1, 0.8
    OPENS.clear()
    rr.cv2.VideoCapture = lambda src, *a: CamCap(src)
    cpu = rr.RTSPReader(CAM, FrameBuffer(), source_url=URL, target_fps=10)
    t = time.monotonic()
    cpu._hung_opens = [(stuck(), t, True), (stuck(), t, True)]
    cpu.start()
    time.sleep(0.5)
    barred = (cpu.reconnect_count, cpu.decoder, list(OPENS))
    for _ in range(30):
        time.sleep(0.1)
        if cpu.decoder and cpu.decoder.startswith("hw-gst"):
            break
    cpu.stop()
    cpu.join(2)
    rr._SW_RETRY_SECS, rr._HUNG_RECENT_SECS = real.sw, real.recent
    check("while GStreamer is barred the CPU reader does not reconnect for the GPU",
          barred[0] == 0 and barred[1] == "ffmpeg" and barred[2] == [URL], str(barred))
    check("...once the stuck opens are old, it goes back to the GPU decoder",
          any("nvv4l2decoder" in o for o in OPENS) and cpu.reconnect_count >= 1
          and cpu._decoder == "hw-gst-h264", f"opens={OPENS} decoder={cpu._decoder}")

    # ----------------------------------------------------------------------
    print("\n3. R3 - the decoder and the lag: on the ui-testing monitor ONLY")
    object.__setattr__(rr.settings, "is_production", False)
    idle = rr.RTSPReader(CAM, FrameBuffer(), source_url=URL)
    check("not running: no decoder, no lag, no CPU time",
          idle.decoder is None and idle.behind_secs is None and idle.cpu_decoding_secs is None)
    rr.cv2.VideoCapture = lambda src, *a: CamCap(src)
    idle._connect("h264")
    idle._behind = 1.234
    check("FFmpeg: the reader knows its lag", idle.decoder == "ffmpeg" and idle.behind_secs == 1.234)
    check("a dev box is never 'on the CPU stop-gap'", idle.cpu_decoding_secs is None)
    LOGS.lines.clear()
    idle._stats_timestamp = time.perf_counter() - 61
    idle._log_stats()
    check("the per-minute line is unchanged (no decoder, no lag figure)",
          bool(LOGS.having("fps=")) and not LOGS.having("decoder=")
          and not LOGS.having("behind="), str(LOGS.lines))
    idle._decoder, idle._behind = "hw-gst-h265", None
    check("on the GPU: no lag figure", idle.behind_secs is None)

    from api import ai_routes, auth, system_routes as sr      # noqa: E402
    gpu = SimpleNamespace(decoder="hw-gst-h265", behind_secs=None, cpu_decoding_secs=None)
    cpu = SimpleNamespace(decoder="ffmpeg", behind_secs=2.46, cpu_decoding_secs=420.7)
    short = SimpleNamespace(decoder="sw-gst-h264", behind_secs=None, cpu_decoding_secs=60.0)
    away = SimpleNamespace(decoder=None, behind_secs=None, cpu_decoding_secs=None)
    registry = SimpleNamespace(get_all=lambda: {"LOUNGE": gpu, "LIVING_ROOM": cpu,
                                                "PORCH": short, "GARDEN": away})
    req = SimpleNamespace(app=SimpleNamespace(state=SimpleNamespace(
        camera_manager=SimpleNamespace(stream_registry=registry))))
    d = ai_routes.ai_decoders(req)
    check("monitor: the GPU camera reads GPU, no lag, no warning",
          d["LOUNGE"] == {"decoder": "hw-gst-h265", "on": "GPU", "behind_secs": None,
                          "cpu_secs": None, "warning": None}, str(d["LOUNGE"]))
    check("monitor: the CPU camera reads CPU, its lag, its minutes and a warning past 5 min",
          d["LIVING_ROOM"]["on"] == "CPU" and d["LIVING_ROOM"]["behind_secs"] == 2.5
          and d["LIVING_ROOM"]["cpu_secs"] == 420
          and "CPU for 7 min" in (d["LIVING_ROOM"]["warning"] or ""), str(d["LIVING_ROOM"]))
    check("monitor: software GStreamer is the CPU; a minute on it is no warning",
          d["PORCH"]["on"] == "CPU" and d["PORCH"]["warning"] is None, str(d["PORCH"]))
    check("monitor: a camera not delivering reads nothing", d["GARDEN"]["on"] is None)
    check("monitor: no camera manager -> an empty answer, not an error",
          ai_routes.ai_decoders(SimpleNamespace(app=SimpleNamespace(
              state=SimpleNamespace()))) == {})
    check("the decoder read needs the console sign-in, like every call (no open door)",
          not auth._matches(auth._PUBLIC_RE, "GET", "/api/v1/ai/decoders")
          and not auth._matches(auth._LOCAL_READ_RE, "GET", "/api/v1/ai/decoders"))

    status = CameraStatus(camera_id="X", camera_name="", room_name="", is_running=True,
                          health_state=CameraHealthState.RUNNING, frames_captured=0,
                          reconnect_count=0, last_frame_time=None)
    check("NOT in the camera status (the camera list API, the other pages)",
          not any(hasattr(status, k) for k in ("decoder", "behind_secs", "cpu_decoding_secs")))
    g = {"backbone_up": True, "recording": {"cameras": []}, "storage": {}, "time": {},
         "internet": None, "state": SimpleNamespace(), "cloud": {},
         "code": {"restart_needed": False},
         "cameras": [{"camera_id": "LIVING_ROOM", "enabled": True, "width": 3840,
                      "height": 2160, "codec": "h264", "cpu_decoding_secs": 4200,
                      "behind_secs": 9.0}]}
    cams = [m for p, c, m in sr._warnings(g) if c == "LIVING_ROOM"]
    check("NOT a /system/status or health problem, however long on the CPU",
          not any("CPU" in m or "decod" in m for m in cams), str(cams))
    saved = (sr.CameraConfig, mtx.path_info, mtx.path_stream_info, sr.illumination.describe)
    try:
        sr.CameraConfig = lambda: SimpleNamespace(get_all=lambda: [CAM])
        mtx.path_info = lambda cid: {"ready": True, "readers": []}
        mtx.path_stream_info = lambda cid: {"codec": "h265"}
        sr.illumination.describe = lambda cid: {}
        row = sr._camera_status(SimpleNamespace(get_status=lambda: {CAM.camera_id: status}))[0]
    finally:
        sr.CameraConfig, mtx.path_info, mtx.path_stream_info, sr.illumination.describe = saved
    check("NOT in /system/status cameras[] (nor the health report built from it)",
          not any(k in row for k in ("decoder", "behind_secs", "cpu_decoding_secs")), str(row))
    import subprocess                                     # noqa: E402
    tracked = subprocess.run(["git", "ls-files", "static"], capture_output=True,
                             text=True, cwd=EDGE).stdout.split()
    pages = [f for f in tracked if f.endswith((".html", ".js")) and "ai/decoders"
             in (EDGE / f).read_text(encoding="utf-8", errors="ignore")]
    check("no page that ships reads it (the bench's own ui-testing monitor alone, "
          "never in git or a release)", pages == [], str(pages))
finally:
    RELEASE.set()
    rr.cv2.VideoCapture = real.vc
    object.__setattr__(rr.settings, "is_production", real.prod)
    mtx.source_state = real.state
    rr._MAX_BEHIND_SECS, rr._BEHIND_HOLD_SECS = real.behind, real.hold
    rr._SW_RETRY_SECS, rr._HUNG_RECENT_SECS = real.sw, real.recent
    rr._OPEN_TIMEOUT_SECS, rr.os.kill = real.timeout, real.kill

print()
if FAILURES:
    print(f"FAILED: {len(FAILURES)}")
    for f in FAILURES:
        print("  -", f)
    sys.exit(1)
print("all checks passed")
