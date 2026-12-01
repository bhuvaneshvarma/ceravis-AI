#!/usr/bin/env python3
"""
The media backbone's LIFECYCLE — how MediaMTX is stopped, how its death is
reported, and that a kill mid-write cannot corrupt the device's config.

Written against the real incident (2026-09-23, 03:34, nightly-reboot window):
    mediamtx exited (code -15) … Error writing trailer of …/LOUNGE-aac: Broken pipe
systemd's default KillMode SIGTERMed MediaMTX at the same instant as the app;
MediaMTX v1.9.x handles ONLY SIGINT, so SIGTERM killed it outright, the open
recording was cut, and a "DOWN" alarm fired for what was a routine shutdown.

  1. stop() uses SIGINT (MediaMTX's graceful path), hard-kills only on timeout
  2. an exit is described truthfully (signal name vs exit code)
  3. an outage is ONE report + ONE recovery — a crash-loop never floods
  4. a real crash-looping child through the real supervisor loop
  5. the systemd unit lets the APP order the shutdown (KillMode=mixed)
  6. config writes are atomic — a failed write leaves the old file intact
  7. the AI reader waits until MediaMTX RECEIVES its path, opens with the
     negotiated codec, and never hangs forever in an open. (The 10:50 symptom:
     both readers stuck in open() from boot, so the AI never got a frame —
     nothing detected, nothing recorded, and the monitor showed NO SIGNAL.)

No MediaMTX, no camera, no network — runs on the dev box and on the device.

    python tests/test_backbone_lifecycle.py
"""
from __future__ import annotations

import io
import os
import signal
import subprocess
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
EDGE = ROOT / "edge"
sys.path.insert(0, str(EDGE))
os.chdir(EDGE)

from livestream import mediamtx_supervisor as sup     # noqa: E402
from config.config_store import ConfigStore    # noqa: E402

FAILURES: list[str] = []


def check(label: str, cond: bool, detail: str = "") -> None:
    print(f"  {'ok  ' if cond else 'FAIL'}  {label}" + (f"  [{detail}]" if detail and not cond else ""))
    if not cond:
        FAILURES.append(label)


class FakeProc:
    """Popen stand-in that records how it was asked to stop."""
    def __init__(self, obeys: bool = True):
        self.obeys, self.calls, self._code = obeys, [], None

    def poll(self):
        return self._code

    def send_signal(self, sig):
        self.calls.append(("signal", sig))
        if self.obeys:
            self._code = 0

    def terminate(self):
        self.calls.append(("terminate",))
        if self.obeys:
            self._code = 0

    def kill(self):
        self.calls.append(("kill",))
        self._code = -9

    def wait(self, timeout=None):
        if self._code is None:
            raise subprocess.TimeoutExpired("mediamtx", timeout)
        return self._code


RECORDS: list[dict] = []
sup.call_log.record = lambda endpoint, ok, **kw: RECORDS.append({"ok": ok, **kw})


# --------------------------------------------------------------------------
print("\n1. stop() asks MediaMTX to close gracefully")
real_os_name = sup.os.name
try:
    sup.os.name = "posix"
    p = FakeProc()
    sup._shutdown(p)
    check("POSIX: SIGINT, the only signal MediaMTX handles",
          p.calls == [("signal", signal.SIGINT)], str(p.calls))
    p = FakeProc(obeys=False)
    sup._shutdown(p, timeout=0.01)
    check("a child that won't go is hard-killed after the timeout",
          p.calls[-1] == ("kill",), str(p.calls))
    sup.os.name = "nt"
    p = FakeProc()
    sup._shutdown(p)
    check("Windows dev box: terminate() (no SIGINT for a child there)",
          p.calls == [("terminate",)], str(p.calls))
finally:
    sup.os.name = real_os_name
p = FakeProc()
p._code = 1
sup._shutdown(p)
check("an already-dead child is left alone", p.calls == [])
sup._shutdown(None)
check("no child at all is a no-op", True)


# --------------------------------------------------------------------------
print("\n2. the exit is described truthfully")
cause = sup._exit_cause(-15)
check("-15 reads as SIGTERM from outside", "SIGTERM" in cause and "outside" in cause, cause)
check("a positive code reads as an exit code", sup._exit_cause(1) == "exited (code 1)")
check("an unknown signal still reads cleanly", "signal 99" in sup._exit_cause(-99))


# --------------------------------------------------------------------------
print("\n3. an outage is one DOWN and one RECOVERED")
s = sup.MediaMTXSupervisor()
RECORDS.clear()
for _ in range(5):                         # a crash-loop: five deaths
    s._outage("exited (code 1)")
check("five deaths in one outage -> ONE DOWN report",
      len(RECORDS) == 1 and RECORDS[0]["ok"] is False, str(RECORDS))
check("DOWN carries the cause", "exited (code 1)" in RECORDS[0].get("error", ""))
s._recovered()
check("recovery closes it with ONE ok INFO record",
      len(RECORDS) == 2 and RECORDS[1]["ok"] is True
      and RECORDS[1]["label"].startswith("INFO · Media backbone RECOVERED"), str(RECORDS[-1:]))
s._outage("was killed by SIGTERM (from outside CERAVIS)")
check("a NEW death after recovery is a new outage -> reported again", len(RECORDS) == 3)


# --------------------------------------------------------------------------
print("\n4. the real supervisor loop against a real crash-looping child")
tmp = Path(tempfile.mkdtemp())
crash = tmp / "crash.py"
crash.write_text("import sys; sys.exit(3)\n")
s = sup.MediaMTXSupervisor()
s._config_file = crash                     # the 'binary' is python, the 'config' the script
s._log_file = tmp / "mediamtx.log"
s._write_config = lambda: None
real_bin = sup.settings.mediamtx_binary
RECORDS.clear()
try:
    object.__setattr__(sup.settings, "mediamtx_binary", sys.executable)
    s._running = True
    import threading
    t = threading.Thread(target=s._run, daemon=True)
    t.start()
    time.sleep(4.5)                        # ~3 deaths at 1s/2s backoff
    s.stop()
    t.join(timeout=35)
finally:
    object.__setattr__(sup.settings, "mediamtx_binary", real_bin)
downs = [r for r in RECORDS if r["ok"] is False]
check("repeated deaths -> exactly ONE DOWN", len(downs) == 1, str(RECORDS))
check("…naming the real exit code", downs and "code 3" in downs[0].get("error", ""),
      str(downs))
check("stop() ends the loop (no respawn after our own stop)", not t.is_alive())


# --------------------------------------------------------------------------
print("\n5. systemd lets the app order its own shutdown")
unit = io.open(ROOT / "edge/infra/systemd/ceravis.service", encoding="utf-8").read()
keys = [l.strip() for l in unit.splitlines() if l.strip() and not l.lstrip().startswith("#")]
check("KillMode=mixed (SIGTERM to the app only, not MediaMTX)", "KillMode=mixed" in keys)
check("graceful HTTP shutdown is bounded",
      any(k.startswith("Environment=UVICORN_TIMEOUT_GRACEFUL_SHUTDOWN=") for k in keys))
check("a stop timeout is declared", any(k.startswith("TimeoutStopSec=") for k in keys))


# --------------------------------------------------------------------------
print("\n6. config writes are atomic")
store = ConfigStore()
store.base_path = tmp
store.save("cameras.json", [{"room_name": "LOUNGE"}])
check("save -> load round-trips", store.load("cameras.json") == [{"room_name": "LOUNGE"}])
try:
    store.save("cameras.json", [{"bad": object()}])     # dies mid-write
except TypeError:
    pass
check("a write that dies midway leaves the OLD file intact",
      store.load("cameras.json") == [{"room_name": "LOUNGE"}])


# --------------------------------------------------------------------------
print("\n7. the AI reader never waits forever")
import threading                                          # noqa: E402
import numpy as np                                        # noqa: E402
from livestream import mediamtx_client as mtx             # noqa: E402
from ingestion import rtsp_reader as rr                   # noqa: E402
from ingestion.frame_buffer import FrameBuffer            # noqa: E402
from schemas.cameras import Camera                        # noqa: E402

real_get = mtx._get_path
try:
    mtx._get_path = lambda name: None
    check("MediaMTX down -> not ready", mtx.source_state("x") == (False, None))
    mtx._get_path = lambda name: {"ready": False, "tracks": ["H264"]}
    check("path not receiving -> not ready", mtx.source_state("x") == (False, None))
    mtx._get_path = lambda name: {"ready": True, "tracks": ["H265", "MPEG-4 Audio"]}
    check("receiving -> ready + the NEGOTIATED codec",
          mtx.source_state("x") == (True, "h265"), str(mtx.source_state("x")))
finally:
    mtx._get_path = real_get

cam = Camera(room_name="LOUNGE", rtsp_url="rtsp://u:p@10.42.0.250:554/stream1")
reader = rr.RTSPReader(cam, FrameBuffer(),
                       source_url="rtsp://127.0.0.1:8554/edgeXYZ/LOUNGE")
check("reader knows its OWN MediaMTX path (slash kept)",
      reader._mtx_path == "edgeXYZ/LOUNGE", str(reader._mtx_path))

OPENS: list = []
CAPS: list = []


class FakeCap:
    def __init__(self, src, opened=True, block: threading.Event | None = None):
        OPENS.append(src)
        if block is not None:
            block.wait()
        self.src, self.opened, self.released = src, opened, False
        CAPS.append(self)

    def isOpened(self):
        return self.opened

    def set(self, *a):
        return True

    def get(self, prop):
        return FakeCap.FPS

    FPS = 0.0

    def read(self):
        return True, np.zeros((36, 64, 3), np.uint8)

    def grab(self):            # FFmpeg: every frame decoded (a subclass's read()
        time.sleep(0.002)      # stalls or blocks it the same way)...
        ok, self._frame = self.read()
        return ok

    def retrieve(self):        # ...only those the AI is given are converted
        frame = getattr(self, "_frame", None)
        return frame is not None, frame

    def release(self):
        self.released = True


real_vc, real_timeout, real_poll = rr.cv2.VideoCapture, rr._OPEN_TIMEOUT_SECS, rr._READY_POLL_SECS
real_prod = rr.settings.is_production
real_state = mtx.source_state
try:
    rr._OPEN_TIMEOUT_SECS = 0.3
    gate = threading.Event()
    rr.cv2.VideoCapture = lambda src, *a: FakeCap(src, block=gate)
    t0 = time.monotonic()
    got = reader._open("hw-gst-h264", "rtspsrc ! fake")
    check("a hung open is ABANDONED at the timeout, not waited on forever",
          got is None and time.monotonic() - t0 < 2.0)
    check("…and remembered as still stuck",
          len(reader._hung_opens) == 1 and reader._hung_opens[0][0].is_alive())

    object.__setattr__(rr.settings, "is_production", True)
    OPENS.clear()
    rr.cv2.VideoCapture = lambda src, *a: FakeCap(src)
    reader._connect("h264")
    check("ONE stuck open does not bar the hardware decoder (it is tried first)",
          bool(OPENS) and "nvv4l2decoder" in OPENS[0] and reader.decoder == "hw-gst-h264",
          str(OPENS))
    reader._capture = None
    rr.cv2.VideoCapture = lambda src, *a: FakeCap(src, block=gate)
    reader._open("hw-gst-h264", "rtspsrc ! fake")          # a second open hangs too
    OPENS.clear()
    rr.cv2.VideoCapture = lambda src, *a: FakeCap(src)
    reader._connect("h264")
    check(f"with {rr._MAX_HUNG_OPENS} opens stuck, only FFmpeg is tried (bounded, no pile-up)",
          OPENS == [reader._source_url], str(OPENS))
    check("…and the reader knows it is on CPU decoding",
          reader.decoder == "ffmpeg" and reader.cpu_decoding_secs is not None)
    gate.set()
    for t, *_ in reader._hung_opens:
        t.join(2)
    check("the abandoned opens, when they finally return, release themselves",
          sum(c.src == "rtspsrc ! fake" and c.released for c in CAPS) == 2)

    OPENS.clear()
    reader._capture = None
    rr.cv2.VideoCapture = lambda src, *a: FakeCap(src, opened=False)
    reader._connect("h265")
    gst = [o for o in OPENS if o != reader._source_url]
    check("known codec -> only that codec's pipelines are tried",
          bool(gst) and all("rtph265depay" in o for o in gst), str(gst))

    # A camera sending far more than the AI takes: the hardware decoder is told
    # to hand over only every Nth frame (learned once, then reused).
    for fps, want in ((25.0, 2), (0.0, 1)):
        skip = rr.RTSPReader(cam, FrameBuffer(),
                             source_url="rtsp://127.0.0.1:8554/edgeXYZ/LOUNGE")
        FakeCap.FPS = fps
        OPENS.clear(); CAPS.clear()
        rr.cv2.VideoCapture = lambda src, *a: FakeCap(src)
        object.__setattr__(rr.settings, "is_production", True)
        skip._connect("h265")
        gst = [o for o in OPENS if o != skip._source_url]
        if want > 1:
            check(f"a {fps:.0f} fps camera is reopened decoding every {want}nd frame",
                  len(gst) == 2 and "drop-frame-interval" not in gst[0]
                  and f"drop-frame-interval={want}" in gst[1] and CAPS[0].released, str(gst))
        else:
            check("an unreported camera rate skips nothing (one open)",
                  len(gst) == 1 and "drop-frame-interval" not in gst[0], str(gst))
        OPENS.clear()
        skip._capture = None
        skip._connect("h265")
        check(f"…the learned skip is reused on reconnect (fps={fps:.0f})",
              len(OPENS) == 1 and (f"drop-frame-interval={want}" in OPENS[0]) == (want > 1),
              str(OPENS))
    FakeCap.FPS = 0.0

    # The whole reader, as at boot: the path is not received yet -> it waits
    # without opening anything -> MediaMTX receives it -> it opens -> frames.
    object.__setattr__(rr.settings, "is_production", False)
    rr._READY_POLL_SECS = 0.05
    states = iter([(False, None)] * 3)
    mtx.source_state = lambda name: next(states, (True, "h264"))
    OPENS.clear()
    rr.cv2.VideoCapture = lambda src, *a: FakeCap(src)
    fb = FrameBuffer()
    boot = rr.RTSPReader(cam, fb, source_url="rtsp://127.0.0.1:8554/edgeXYZ/LOUNGE",
                         target_fps=50)
    boot.start()
    time.sleep(1.0)
    fed = fb.get(cam.camera_id) is not None      # (stop() clears the buffer)
    boot.stop()
    boot.join(2)
    check("no open is attempted while MediaMTX isn't receiving the path",
          len(OPENS) == 1, str(OPENS))
    check("once it is, the AI gets frames",
          boot.frames_captured > 0 and fed,
          str(boot.frames_captured))

    # A decoder skip that no longer feeds the AI (the camera slowed down in
    # low light) is dropped: the reader reconnects decoding every frame. Only
    # the GPU decoder applies a skip, so this runs on it.
    object.__setattr__(rr.settings, "is_production", True)
    real_check, real_need = rr._SKIP_CHECK_SECS, rr._ai_fps
    rr._SKIP_CHECK_SECS, rr._ai_fps = 0.2, (lambda: 1e6)
    mtx.source_state = lambda name: (True, "h264")
    starve = rr.RTSPReader(cam, FrameBuffer(), source_url="rtsp://127.0.0.1:8554/edgeXYZ/LOUNGE",
                           target_fps=50)
    starve._decode_every = 2
    starve.start()
    time.sleep(1.0)
    starve.stop()
    starve.join(2)
    rr._SKIP_CHECK_SECS, rr._ai_fps = real_check, real_need
    check("a skip that starves the AI is dropped for good (decode every frame)",
          starve._decode_every == 1 and starve.reconnect_count >= 1,
          f"every={starve._decode_every} reconnects={starve.reconnect_count}")

    # CPU decoding is a stop-gap: a reader that could only open FFmpeg goes
    # back for the hardware decoder every _SW_RETRY_SECS.
    real_sw = rr._SW_RETRY_SECS
    rr._SW_RETRY_SECS = 0.2
    object.__setattr__(rr.settings, "is_production", True)
    OPENS.clear()
    rr.cv2.VideoCapture = lambda src, *a: FakeCap(src, opened=not src.startswith("rtspsrc"))
    sw = rr.RTSPReader(cam, FrameBuffer(), source_url="rtsp://127.0.0.1:8554/edgeXYZ/LOUNGE",
                       target_fps=50)
    sw.start()
    time.sleep(1.0)
    sw.stop()
    sw.join(2)
    rr._SW_RETRY_SECS = real_sw
    hw_tries = sum("nvv4l2decoder" in o for o in OPENS)
    check("a reader on software decoding goes back for the hardware decoder",
          sw.reconnect_count >= 1 and hw_tries >= 2,
          f"reconnects={sw.reconnect_count} hw tries={hw_tries}")

    # stop() must never free a capture while the reader thread is inside
    # read() (a use-after-free that aborted the process at a later thread exit).
    class SlowCap(FakeCap):
        in_read = False
        bad = []

        def read(self):
            SlowCap.in_read = True
            time.sleep(0.05)
            SlowCap.in_read = False
            return True, np.zeros((36, 64, 3), np.uint8)

        def release(self):
            SlowCap.bad.append(SlowCap.in_read)
            self.released = True
    object.__setattr__(rr.settings, "is_production", False)
    rr.cv2.VideoCapture = lambda src, *a: SlowCap(src)
    slow = rr.RTSPReader(cam, FrameBuffer(), source_url="rtsp://127.0.0.1:8554/edgeXYZ/LOUNGE",
                         target_fps=50)
    slow.start()
    time.sleep(0.5)
    slow.stop()
    slow.join(2)
    check("stop(): the capture is released after read() returns, never during it",
          SlowCap.bad and not any(SlowCap.bad), str(SlowCap.bad))
    check("...and the reader has ended", not slow._thread.is_alive())

    # A STALLED read (bench + prodtest SIGSEGVs, 2026-11-16..18): the watchdog
    # must never release a capture whose read() is running. It abandons the
    # stuck reader; a new generation takes over at once; the stuck one releases
    # its OWN capture when read() finally returns.
    class StallCap(FakeCap):
        gate = threading.Event()
        bad: list = []
        n = 0

        def __init__(self, src, *a, **k):
            super().__init__(src)
            StallCap.n += 1
            self.stalls = StallCap.n == 1          # only the first capture hangs
            self.reading = False

        def read(self):
            self.reading = True
            try:
                if self.stalls:
                    StallCap.gate.wait()
                    return False, None
                time.sleep(0.02)
                return True, np.zeros((36, 64, 3), np.uint8)
            finally:
                self.reading = False

        def release(self):
            StallCap.bad.append(self.reading)
            self.released = True
    real_stall = rr.settings.camera_stall_reconnect_secs
    object.__setattr__(rr.settings, "camera_stall_reconnect_secs", 1.0)
    rr.cv2.VideoCapture = lambda src, *a: StallCap(src)
    fb = FrameBuffer()
    st = rr.RTSPReader(cam, fb, source_url="rtsp://127.0.0.1:8554/edgeXYZ/LOUNGE",
                       target_fps=50)
    st.start()
    first = None
    for _ in range(60):
        time.sleep(0.1)
        if StallCap.n >= 2 and st.frames_captured > 0:
            break
    first = next(c for c in CAPS if isinstance(c, StallCap))
    check("a stalled read: a NEW reader takes over and the AI gets frames again",
          StallCap.n >= 2 and st.frames_captured > 0 and fb.get(cam.camera_id) is not None,
          f"captures={StallCap.n} frames={st.frames_captured}")
    check("…the stuck capture is NOT released while its read() runs",
          not first.released and not any(StallCap.bad), str(StallCap.bad))
    StallCap.gate.set()                          # the stuck read finally returns
    time.sleep(0.5)
    check("…and once read() returns, the stuck thread releases its OWN capture",
          first.released and not any(StallCap.bad), str(StallCap.bad))
    st.stop()
    st.join(2)
    check("stop(): no capture ever released during a read", not any(StallCap.bad))

    # Reads that never come back: bounded — a clean service restart is asked
    # for (SIGUSR1, the nightly refresh), never an endless pile of stuck threads.
    class DeadCap(FakeCap):
        forever = threading.Event()

        def read(self):
            DeadCap.forever.wait()
            return False, None
    kills: list = []
    real_kill, real_max = rr.os.kill, rr._MAX_STUCK_READS
    rr.os.kill = lambda pid, sig: kills.append(sig)
    rr._MAX_STUCK_READS = 2
    rr.cv2.VideoCapture = lambda src, *a: DeadCap(src)
    dead = rr.RTSPReader(cam, FrameBuffer(), source_url="rtsp://127.0.0.1:8554/edgeXYZ/LOUNGE",
                         target_fps=50)
    try:
        dead.start()
        usr1 = getattr(rr.signal, "SIGUSR1", None)     # none on a Windows dev box
        want = [usr1] if usr1 is not None else []
        for _ in range(80):
            time.sleep(0.1)
            if dead._restart_asked:
                break
        check(f"{rr._MAX_STUCK_READS} reads stuck -> ONE clean restart asked (SIGUSR1)",
              dead._restart_asked and kills == want, str(kills))
        time.sleep(1.5)
        check("…asked once, and no further readers are piled up",
              kills == want and len(dead._stuck_reads) == rr._MAX_STUCK_READS,
              f"kills={kills} stuck={len(dead._stuck_reads)}")
    finally:
        dead.stop()
        DeadCap.forever.set()
        rr.os.kill, rr._MAX_STUCK_READS = real_kill, real_max
        object.__setattr__(rr.settings, "camera_stall_reconnect_secs", real_stall)
finally:
    rr.cv2.VideoCapture, rr._OPEN_TIMEOUT_SECS = real_vc, real_timeout
    rr._READY_POLL_SECS = real_poll
    mtx.source_state = real_state
    object.__setattr__(rr.settings, "is_production", real_prod)

print("\nthe hardware frame stays BGRx; only what is used loses the 4th channel")
import numpy as np                                           # noqa: E402
from common import clock                                     # noqa: E402
from common.crops import crop_person                         # noqa: E402
from common.letterbox import letterbox                       # noqa: E402
from ingestion import illumination                           # noqa: E402
hw_pipe = rr.RTSPReader(cam, FrameBuffer(), source_url="rtsp://x/LOUNGE")._gst_pipeline("h265", hw=True)
sw_pipe = rr.RTSPReader(cam, FrameBuffer(), source_url="rtsp://x/LOUNGE")._gst_pipeline("h265", hw=False)
check("hardware path: BGRx from nvvidconv to the app, no CPU videoconvert",
      "format=BGRx ! appsink" in hw_pipe and "videoconvert" not in hw_pipe, hw_pipe)
check("software fallback: BGR, as before", "videoconvert ! video/x-raw,format=BGR ! appsink" in sw_pipe)
bgrx = np.zeros((90, 160, 4), np.uint8)
bgrx[..., 0], bgrx[..., 1], bgrx[..., 2], bgrx[..., 3] = 10, 20, 30, 255
fb = FrameBuffer()
fb.update("C", bgrx, 1, clock.now(), 10.0)
fd = fb.get("C")
check("the buffer keeps the frame as delivered", fd.image is bgrx)
check("the whole-frame BGR view is made on first use, and kept",
      fd.frame.shape == (90, 160, 3) and fd.frame is fd.frame
      and tuple(fd.frame[0, 0]) == (10, 20, 30))
crop, _, _ = crop_person(fd.image, 10, 10, 50, 60)
check("a person crop is 3-channel BGR", crop.ndim == 3 and crop.shape[2] == 3
      and tuple(crop[5, 5]) == (10, 20, 30))
canvas, *_ = letterbox(fd.image, 64)
check("the letterboxed model input is 3-channel", canvas.shape == (64, 64, 3))
check("the light meter reads a BGRx frame like BGR",
      illumination.measure(bgrx) == illumination.measure(bgrx[..., :3].copy()))
bgr = np.ascontiguousarray(bgrx[..., :3])
fb.update("C", bgr, 2, clock.now(), 10.0)
check("a software-decoded BGR frame passes through untouched", fb.get("C").frame is bgr)


if FAILURES:
    print(f"\n{len(FAILURES)} FAILED: " + "; ".join(FAILURES))
    sys.exit(1)
print("\nall backbone-lifecycle checks passed")
