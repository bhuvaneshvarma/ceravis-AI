from __future__ import annotations

"""
Decodes ONE camera's stream into the FrameBuffer for the AI pipeline.

With the MediaMTX backbone up, the source is the rock-solid localhost
restream (rtsp://127.0.0.1:8554/<camera>) — MediaMTX owns the actual camera
connection, its flaky WiFi transport and its reconnects, and fans the same
compressed stream out to live view / recording without re-encoding. This
reader is then purely: pull loopback RTSP -> hardware-decode -> BGRx frames.

These frames feed the AI and nothing else: no viewer is ever served from
here, so the path is tuned solely for handing YOLO the freshest frame — no
jitterbuffer, no pacing, no queue (see _gst_pipeline).

Fallback (dev box / MediaMTX missing): reads the camera's RTSP URL directly
over TCP. Same decode ladder either way:
    hw GStreamer (nvv4l2decoder) -> sw GStreamer (avdec) -> plain FFmpeg.

Via MediaMTX the reader opens its path only once MediaMTX is RECEIVING it,
with the depayloader for the codec negotiated on that path; direct reads try
both. Every open is time-bounded: a GStreamer open inside OpenCV can block
forever (2026-09-23: at boot, with the cameras still joining the hotspot, a
cascade of failed opens left both readers stuck in open() for 7 hours — the AI
got no frame, so nothing was detected or recorded, silently).
"""

import logging
import os
import signal
import threading
import time
from datetime import datetime
from urllib.parse import urlparse

import cv2

from common import clock
from config.settings import settings
from ingestion.camera_status import CameraHealthState
from ingestion.frame_buffer import FrameBuffer
from schemas.cameras import Camera


logger = logging.getLogger("ingestion")

# Longest a single capture open may take. A healthy loopback open prerolls on
# the first keyframe (~1-2 s at these cameras' GOP); past this it is hung.
_OPEN_TIMEOUT_SECS = 20.0
# How often a reader re-asks MediaMTX whether its path is receiving yet — a
# local HTTP call, so it is cheap and the AI starts within seconds of the camera.
_READY_POLL_SECS = 2.0
_SKIP_CHECK_SECS = 10.0    # window over which a decoder skip must still feed the AI
# CPU decoding is a stop-gap, never a home: only the GPU decoder (nvv4l2decoder)
# keeps up with every camera. A GStreamer open waits for its first frame with no
# time limit, and a camera dropping during the open can leave it there for good;
# such an open is abandoned after _OPEN_TIMEOUT_SECS. GStreamer is skipped only
# while _MAX_HUNG_OPENS opens abandoned in the last _HUNG_RECENT_SECS are still
# stuck (a camera reconnect storm), and a reader on the CPU goes back for the
# GPU every _SW_RETRY_SECS once it may. (Bench, 2026-12-01: with every stuck
# open counted for good, two that never returned kept both cameras on the CPU
# until a restart, and the 2-minute retry reconnected straight back to the CPU.)
# Opens still stuck past _MAX_STUCK_OPENS for one camera ask for the clean
# service restart, which frees them: a bounded pile, never a growing one.
_MAX_HUNG_OPENS = 2
_HUNG_RECENT_SECS = 600.0
_MAX_STUCK_OPENS = 4
_SW_RETRY_SECS = 120.0
# FFmpeg's own limits (OpenCV's interrupt callback; 30 s each by default): an
# open gives up before _OPEN_TIMEOUT_SECS would abandon it, a read before the
# stall watchdog would, so an FFmpeg capture always ends on its own thread.
_FFMPEG_OPEN_TIMEOUT_MS = 15000
_FFMPEG_READ_TIMEOUT_MS = 5000
# FFmpeg hands frames over strictly in order and leaves the rest queued in its
# socket, so a CPU decoder slower than the camera falls further behind live
# every second (bench, 2026-12-01: the 4K H.265 living room decodes ~17 of its
# 25 frames a second on the CPU; paced at 15 it ran 21-28 s late until MediaMTX
# dropped its packets). The reader measures that from the frames' own
# timestamps (_LiveLag) and, once it has stayed more than _MAX_BEHIND_SECS
# behind for _BEHIND_HOLD_SECS, reconnects: a new session starts at live. The
# hold rides out a Wi-Fi hiccup that the decoder catches up from by itself.
_MAX_BEHIND_SECS = 3.0
_BEHIND_HOLD_SECS = 5.0
_TIMESTAMP_JUMP_SECS = 5.0   # a bigger step between two frames starts a new timeline


def _ai_fps() -> float:
    """The most frames per second any AI stage takes from a camera."""
    return max(settings.detection_fps, settings.pose_fps, 1.0)
# Longest a reader waits on releasing ITS OWN capture (a wedged GStreamer
# pipeline can block in release()). Past this bound the release is abandoned.
_RELEASE_TIMEOUT_SECS = 3.0
# How long stop() waits for the reader thread to leave read() on its own.
_STOP_WAIT_SECS = 2.0
# ONE RULE: a capture is released only by the thread that reads it. Releasing it
# from another thread while read() runs frees the decoder under that read — the
# process dies with SIGSEGV (bench + prodtest, 2026-11-16..18: every crash came
# right after "STALLED — forcing a reader reconnect", which did exactly that).
# So a stalled read is ABANDONED instead: a new reader generation takes over at
# once, and the stuck thread releases its own capture whenever read() returns
# (MediaMTX closing the session does that). Reads still stuck past this count
# for one camera ask for a clean service restart (the nightly refresh's SIGUSR1,
# exit 75) — one ordered restart, never a hard crash, never a pile-up.
_MAX_STUCK_READS = 3


class _LiveLag:
    """How far an in-order decoder runs behind the live stream, from the frames'
    own timestamps: wall time minus stream time, against the most caught-up
    frame of this connection. 0 while the decoder keeps up; it grows by the
    decoder's shortfall when it cannot. A stream without timestamps reads 0."""

    def __init__(self) -> None:
        self.behind = 0.0
        self._best: float | None = None       # smallest (wall - stream) so far
        self._last: float | None = None       # stream time of the previous frame
        self._over_since: float | None = None

    def update(self, now: float, stream_secs: float) -> float:
        last, self._last = self._last, stream_secs
        if last is not None and stream_secs == last:
            return self.behind                         # no new timestamp
        offset = now - stream_secs
        if (self._best is None or stream_secs < last
                or stream_secs - last > _TIMESTAMP_JUMP_SECS):
            self._best = offset                        # first frame, or a new timeline
        self._best = min(self._best, offset)
        self.behind = offset - self._best
        return self.behind

    def too_far(self, now: float) -> bool:
        """More than _MAX_BEHIND_SECS behind for _BEHIND_HOLD_SECS straight."""
        if self.behind <= _MAX_BEHIND_SECS:
            self._over_since = None
            return False
        if self._over_since is None:
            self._over_since = now
        return now - self._over_since >= _BEHIND_HOLD_SECS


class RTSPReader:
    """One camera, one daemon thread, frames into the FrameBuffer."""

    def __init__(
        self,
        camera: Camera,
        frame_buffer: FrameBuffer,
        source_url: str | None = None,
        target_fps: int | None = None,
    ) -> None:
        self._camera = camera
        self._frame_buffer = frame_buffer
        # MediaMTX localhost restream when the backbone is up, else the camera.
        self._source_url = source_url or camera.rtsp_url
        self._target_fps = target_fps or settings.target_camera_fps
        self._via_mediamtx = source_url is not None
        self._mtx_path = (urlparse(self._source_url).path.lstrip("/")
                          if self._via_mediamtx else None)
        # Opens abandoned after _OPEN_TIMEOUT_SECS that have STILL not returned,
        # each with the monotonic instant it was abandoned (see _MAX_HUNG_OPENS).
        self._hung_opens: list[tuple[threading.Thread, float]] = []
        self._gst_barred = False                # GStreamer skipped at the last connect
        self._gst_tried_at = 0.0                # monotonic, of the last GStreamer try
        self._was_ready: bool | None = None     # last logged path readiness
        self._decode_every: int | None = None   # hw decoder frame skip, learned once
        self._decoder: str | None = None        # how the current connection decodes
        self._source_rechecked = False          # this connect asked again after a GPU failure
        self._cpu_since: float | None = None    # monotonic: the CPU stop-gap began
        self._behind: float | None = None       # FFmpeg: seconds behind live

        self._capture: cv2.VideoCapture | None = None
        # The capture already handed to _release — never released twice.
        self._released_cap: cv2.VideoCapture | None = None
        self._release_lock = threading.Lock()
        # Reader generation: a thread whose generation is no longer current has
        # been abandoned (stalled read, stop) and only cleans up after itself.
        self._gen = 0
        self._stuck_reads: list[threading.Thread] = []
        self._restart_asked = False
        self._thread: threading.Thread | None = None
        self._watchdog_thread: threading.Thread | None = None
        self._running = False

        self._frame_id = 0
        self._frames_captured = 0
        self._reconnect_count = 0
        self._last_frame_time: datetime | None = None
        # Monotonic instant of the last delivered frame (and of each connect), for
        # the stall watchdog — monotonic so a clock step can't misfire it. 0 until
        # the first connection, so the watchdog stays disarmed before then.
        self._last_frame_monotonic = 0.0
        self._health_state = CameraHealthState.OFFLINE
        self._connected_at: float | None = None     # monotonic, of the current connection

        self._fps_lock = threading.Lock()
        self._fps_counter = 0
        self._fps_window_start = time.perf_counter()
        self._current_fps = 0.0
        self._stats_timestamp = time.perf_counter()

    # ---- properties ----------------------------------------------------
    @property
    def camera_id(self) -> str:
        return self._camera.camera_id

    @property
    def is_running(self) -> bool:
        return self._running

    @property
    def frames_captured(self) -> int:
        return self._frames_captured

    @property
    def reconnect_count(self) -> int:
        return self._reconnect_count

    @property
    def last_frame_time(self) -> datetime | None:
        return self._last_frame_time

    @property
    def health_state(self) -> CameraHealthState:
        return self._health_state

    @property
    def current_fps(self) -> float:
        with self._fps_lock:
            return self._current_fps

    @property
    def connected_secs(self) -> float | None:
        """How long the current connection has delivered video — this camera's
        uptime. None while it is not running (connecting, reconnecting, off)."""
        since = self._connected_at
        if since is None or self._health_state != CameraHealthState.RUNNING:
            return None
        return time.monotonic() - since

    @property
    def decoder(self) -> str | None:
        """How the current connection decodes: hw-gst-<codec> on the GPU,
        sw-gst-<codec> or ffmpeg on the CPU. None while not running."""
        return self._decoder if self._health_state == CameraHealthState.RUNNING else None

    @property
    def behind_secs(self) -> float | None:
        """How far the AI's frames run behind live, where that can grow: FFmpeg,
        which hands frames over in order. None on the GStreamer paths, whose
        appsink keeps only the newest frame."""
        return self._behind if self.decoder == "ffmpeg" else None

    @property
    def cpu_decoding_secs(self) -> float | None:
        """How long this camera has been decoded on the CPU where the GPU
        decoder is expected (a production device), across reconnects. None on
        the GPU, and while the camera is away."""
        since = self._cpu_since
        return None if since is None else time.monotonic() - since

    # ---- lifecycle ------------------------------------------------------
    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._spawn_reader()
        self._watchdog_thread = threading.Thread(
            target=self._watchdog, daemon=True, name=f"rtsp-wd-{self.camera_id}")
        self._watchdog_thread.start()

    def _spawn_reader(self) -> None:
        """Start a reader thread for the CURRENT generation."""
        self._thread = threading.Thread(
            target=self._run, args=(self._gen,), daemon=True,
            name=f"rtsp-{self.camera_id}-{self._gen}")
        self._thread.start()

    def stop(self) -> None:
        """Stop the reader. Its thread leaves read() (a frame arrives within a
        fraction of a second) and releases its own capture. Never released from
        here (see _MAX_STUCK_READS): a reader still inside read() after
        _STOP_WAIT_SECS is left to release it when read() returns — it is a
        daemon thread, so it never holds the process at exit."""
        self._running = False
        self._gen += 1
        self._health_state = CameraHealthState.OFFLINE
        self._cpu_since = None
        t = self._thread
        if t is not None and t is not threading.current_thread():
            t.join(_STOP_WAIT_SECS)
            if t.is_alive():
                logger.warning("camera=%s reader still inside read() at stop — it "
                               "releases its capture when the read returns",
                               self.camera_id)

    def _release(self, cap: cv2.VideoCapture | None, why: str) -> None:
        """Release `cap` once — whichever of stop / watchdog / the read loop gets
        there first — on a helper thread, waiting at most _RELEASE_TIMEOUT_SECS.
        A release that does not come back is abandoned (logged), so no caller —
        least of all the shutdown path — can be held by a wedged pipeline."""
        if cap is None:
            return
        with self._release_lock:
            if cap is self._released_cap:
                return
            self._released_cap = cap
        done = threading.Event()

        def work() -> None:
            try:
                cap.release()
            except Exception:
                logger.exception("capture release (%s) failed camera=%s",
                                 why, self.camera_id)
            finally:
                done.set()

        threading.Thread(target=work, daemon=True,
                         name=f"rtsp-release-{self.camera_id}").start()
        if not done.wait(_RELEASE_TIMEOUT_SECS):
            logger.error("camera=%s capture release (%s) HUNG for %.0fs — "
                         "abandoned; carrying on", self.camera_id, why,
                         _RELEASE_TIMEOUT_SECS)

    def _watchdog(self) -> None:
        """Self-heal the SILENT stall: a loopback session that stops delivering
        frames while cv2.read() stays blocked (no error, no EOS) — the read loop
        is stuck INSIDE read() and its post-read timeout never runs, while the AI
        starves. This thread notices frames have stopped and hands the camera to
        a NEW reader generation (_abandon_stuck_read); the stuck one is never
        touched from here. Armed only while RUNNING and after the first
        connection, so a normal first-frame wait is never cut short."""
        timeout = max(1.0, settings.camera_stall_reconnect_secs)
        while self._running:
            time.sleep(1.0)
            if self._health_state != CameraHealthState.RUNNING:
                continue
            last = self._last_frame_monotonic
            if not last:
                continue
            idle = time.monotonic() - last
            if idle <= timeout:
                continue
            logger.warning(
                "camera=%s STALLED — %.1fs with no frame while the backbone still "
                "serves the path; forcing a reader reconnect", self.camera_id, idle)
            # Re-arm the window first so we don't fire again during the reconnect.
            self._last_frame_monotonic = time.monotonic()
            self._abandon_stuck_read()

    def _abandon_stuck_read(self) -> None:
        """Leave the stuck reader to finish (and release its own capture) on its
        own; a new generation reconnects now. Too many still stuck for this
        camera: one clean service restart instead of a growing pile."""
        stuck = self._thread
        self._stuck_reads = [t for t in self._stuck_reads if t.is_alive()]
        if stuck is not None and stuck.is_alive():
            self._stuck_reads.append(stuck)
        self._frame_buffer.clear(self.camera_id)
        self._gen += 1
        self._capture = None                  # the stuck thread holds its own copy
        self._reconnect_count += 1
        self._health_state = CameraHealthState.RECONNECTING
        if len(self._stuck_reads) >= _MAX_STUCK_READS:
            self._request_restart(f"{len(self._stuck_reads)} reads stuck inside the decoder")
            return
        self._spawn_reader()

    def _request_restart(self, why: str) -> None:
        """Ask the service for the nightly refresh's clean restart (main.py:
        SIGUSR1 -> ordered shutdown -> exit 75 -> systemd starts it again)."""
        if self._restart_asked:
            return
        self._restart_asked = True
        logger.error("camera=%s %s — restarting the service cleanly", self.camera_id, why)
        try:
            os.kill(os.getpid(), signal.SIGUSR1)
        except (AttributeError, OSError, ValueError):   # no SIGUSR1 (dev PC)
            logger.error("camera=%s clean restart unavailable here — the camera "
                         "stays off until the service restarts", self.camera_id)

    def join(self, timeout: float | None = None) -> None:
        if self._thread is not None:
            self._thread.join(timeout)

    # ---- connection -------------------------------------------------------
    def _gst_pipeline(self, codec: str, hw: bool) -> str:
        depay = ("rtph265depay ! h265parse" if codec == "h265"
                 else "rtph264depay ! h264parse")
        skip = self._decode_every or 1
        # Hardware: the GPU's converter (nvvidconv) hands over BGRx and the
        # frame goes to the app as it is — no CPU colour pass over every 4K
        # frame (bench, 2026-10-01: the reader 48% -> 25% of a core on the 4K
        # camera). Only what is used loses the fourth channel (ingestion/
        # frame_data.py). Software fallback: BGR, as before.
        decode = (("nvv4l2decoder" + (f" drop-frame-interval={skip}" if skip > 1 else ""))
                  + " ! nvvidconv ! video/x-raw,format=BGRx"
                  if hw else
                  ("avdec_h265" if codec == "h265" else "avdec_h264")
                  + " ! videoconvert ! video/x-raw,format=BGR")
        # ZERO added buffering between the camera and YOLO, on purpose:
        #   latency=0        the loopback pull is interleaved TCP — every packet
        #                    arrives, in order, so the jitterbuffer has nothing
        #                    to absorb and any depth is pure delay. (MediaMTX
        #                    already handled the real network jitter camera-side.)
        #   NO drop-on-latency — the flag DROPS packets when reassembly exceeds
        #                    the budget, which is exactly what movement's big
        #                    P-frames do: incomplete frames the AI reads as noise.
        #   appsink drop=true max-buffers=1 — freshness is owned here: always the
        #                    newest COMPLETE frame, backlog discarded.
        # So the reader is integrity AND immediacy, not a trade-off between them.
        return (
            f"rtspsrc location={self._source_url} protocols=tcp "
            f"latency={int(settings.rtsp_latency_ms)} ! "
            f"{depay} ! {decode} ! "
            f"appsink drop=true max-buffers=1 sync=false"
        )

    def _open(self, name: str, pipeline: str | None) -> cv2.VideoCapture | None:
        """Open a capture, but never unboundedly: the open runs on a helper
        thread and is ABANDONED after _OPEN_TIMEOUT_SECS (logged loudly). If the
        abandoned open ever returns, it releases its own capture."""
        box: dict = {}
        lock = threading.Lock()
        done = threading.Event()

        def work() -> None:
            cap = None
            try:
                if pipeline is None:
                    # No queue setting bounds FFmpeg's backlog (it has no
                    # appsink; CAP_PROP_BUFFERSIZE is ignored, bench 2026-12-01):
                    # _run takes every frame instead. Its own time limits end
                    # a hung open or read on this thread.
                    cap = cv2.VideoCapture(self._source_url, cv2.CAP_FFMPEG, [
                        cv2.CAP_PROP_OPEN_TIMEOUT_MSEC, _FFMPEG_OPEN_TIMEOUT_MS,
                        cv2.CAP_PROP_READ_TIMEOUT_MSEC, _FFMPEG_READ_TIMEOUT_MS])
                else:
                    cap = cv2.VideoCapture(pipeline, cv2.CAP_GSTREAMER)
            except (RuntimeError, ValueError, OSError, cv2.error):
                logger.warning("Open via %s raised camera=%s", name, self.camera_id)
            with lock:
                box["cap"] = cap
                done.set()
                abandoned = box.get("abandoned")
            if abandoned and cap is not None:
                cap.release()

        t = threading.Thread(target=work, daemon=True,
                             name=f"rtsp-open-{self.camera_id}")
        t.start()
        done.wait(_OPEN_TIMEOUT_SECS)
        with lock:
            if done.is_set():
                return box["cap"]
            box["abandoned"] = True
        self._hung_opens.append((t, time.monotonic(), pipeline is not None))
        logger.error("camera=%s open via %s HUNG for %.0fs — abandoned; the reader "
                     "carries on", self.camera_id, name, _OPEN_TIMEOUT_SECS)
        stuck = sum(1 for h, _, _ in self._hung_opens if h.is_alive())
        if stuck >= _MAX_STUCK_OPENS:
            self._request_restart(f"{stuck} opens stuck inside the decoder")
        return None

    def _recent_hung_opens(self) -> int:
        """GStreamer opens still stuck that hung in the last _HUNG_RECENT_SECS.
        Older ones, and FFmpeg's, never bar GStreamer; they only count towards
        _MAX_STUCK_OPENS."""
        now = time.monotonic()
        self._hung_opens = [h for h in self._hung_opens if h[0].is_alive()]
        return sum(1 for _, at, gst in self._hung_opens
                   if gst and now - at < _HUNG_RECENT_SECS)

    def _connect(self, codec: str | None = None) -> bool:
        self._health_state = CameraHealthState.CONNECTING
        self._connected_at = None
        # The plain-FFmpeg fallback honors this env var; interleaved TCP avoids
        # UDP loss artifacts on every link we use (loopback or direct).
        os.environ["OPENCV_FFMPEG_CAPTURE_OPTIONS"] = "rtsp_transport;tcp"

        codecs = [codec] if codec else ["h264", "h265"]
        self._source_rechecked = False
        # The GPU decoder (hw GStreamer) first, always; the CPU (sw GStreamer,
        # then FFmpeg) only while the GPU cannot open a stream that is still
        # live, and only until the next _SW_RETRY_SECS. GStreamer is skipped
        # while GStreamer opens that hung recently are still stuck (a camera
        # reconnect storm): FFmpeg, until they have aged out.
        attempts: list[tuple[str, str | None]] = []
        if settings.is_production:
            recent = self._recent_hung_opens()
            barred = recent >= _MAX_HUNG_OPENS
            if barred and not self._gst_barred:
                logger.warning("camera=%s GStreamer skipped: %d opens that hung in the last "
                               "%.0f min are still stuck — decoding on the CPU until they "
                               "age out", self.camera_id, recent, _HUNG_RECENT_SECS / 60)
            self._gst_barred = barred
            if not barred:
                self._gst_tried_at = time.monotonic()
                attempts += [(f"hw-gst-{c}", self._gst_pipeline(c, hw=True)) for c in codecs]
                attempts += [(f"sw-gst-{c}", self._gst_pipeline(c, hw=False)) for c in codecs]
        attempts.append(("ffmpeg", None))

        for name, pipeline in attempts:
            if (not name.startswith("hw-gst") and self._via_mediamtx
                    and self._gpu_failed_for_absent_source(attempts)):
                return False
            cap = self._open(name, pipeline)
            if cap is not None and cap.isOpened():
                if name.startswith("hw-gst") and self._learn_decode_skip(cap):
                    self._release(cap, "decode skip")   # reopen with the skip applied
                    return self._connect(codec)
                self._capture = cap
                self._decoder = name
                self._behind = 0.0 if name == "ffmpeg" else None
                if not settings.is_production or name.startswith("hw-gst"):
                    self._cpu_since = None
                elif self._cpu_since is None:
                    self._cpu_since = time.monotonic()
                self._health_state = CameraHealthState.RUNNING
                logger.info("Connected camera=%s via %s (%s)", self.camera_id, name,
                            "mediamtx" if self._via_mediamtx else "direct")
                return True
            if cap is not None:
                cap.release()
                logger.warning("Open via %s failed camera=%s", name, self.camera_id)
        return False

    def _gpu_failed_for_absent_source(self, attempts: list) -> bool:
        """After the GPU decoder failed: is the stream itself gone? Then the
        reader waits for it again (_run) instead of falling to the CPU — a
        camera dropping mid-open is not a GPU problem, and the CPU taken
        instead held it for _SW_RETRY_SECS (bench, 2026-12-18). Asked once per
        connect, only when the GPU was tried."""
        if not any(n.startswith("hw-gst") for n, _ in attempts):
            return False
        if self._source_rechecked:
            return False
        self._source_rechecked = True
        ready, _ = self._wait_for_source()
        if not ready:
            logger.info("camera=%s GPU open failed while MediaMTX lost the stream — "
                        "waiting for it again, not falling to the CPU", self.camera_id)
        return not ready

    def _learn_decode_skip(self, cap: cv2.VideoCapture) -> bool:
        """Once per reader: let the hardware decoder hand over only every Nth
        frame when the camera sends far more than the AI takes (at most
        max(detection_fps, pose_fps)). Every frame handed over is copied out of
        video memory and colour-converted on the CPU whether or not anyone uses
        it — measured 2026-09-24: a 25 fps 4K camera cost 0.82 of a core, 0.46
        at every 2nd frame. An unreported camera rate (0) skips nothing. True
        when the capture must be reopened for the skip to apply."""
        if self._decode_every is not None:
            return False
        src = cap.get(cv2.CAP_PROP_FPS) or 0.0
        need = _ai_fps()
        self._decode_every = max(1, int(src // need))
        if self._decode_every > 1:
            logger.info("camera=%s decoding every %d frames (camera %.0f fps, AI needs %.0f)",
                        self.camera_id, self._decode_every, src, need)
        return self._decode_every > 1

    def _wait_for_source(self) -> tuple[bool, str | None]:
        """Via MediaMTX: (ready, codec) of this reader's path. Direct: always
        ready, codec unknown. Logs each ready/not-ready TRANSITION once."""
        if not self._via_mediamtx:
            return True, None
        from livestream.mediamtx_client import source_state
        ready, codec = source_state(self._mtx_path)
        if ready != self._was_ready:
            self._was_ready = ready
            if ready:
                logger.info("camera=%s MediaMTX is receiving %s (%s) — opening",
                            self.camera_id, self._mtx_path, codec or "codec unknown")
            else:
                logger.warning("camera=%s waiting — MediaMTX is not receiving %s "
                               "yet (camera offline/joining, or MediaMTX down)",
                               self.camera_id, self._mtx_path)
        return ready, codec

    # ---- main loop ---------------------------------------------------------
    def _run(self, gen: int = 0) -> None:
        """One reader generation. It owns every capture it opens and is the only
        thread that ever releases one; once abandoned (a newer generation, or
        stop) it releases what it holds when read() returns, and leaves."""
        def current() -> bool:
            return self._running and self._gen == gen

        reconnect_delay = settings.reconnect_delay_secs
        # The AI is handed at most target_fps frames a second (<= 0: every frame
        # the camera sends). The frame buffer keeps only the newest, so this sets
        # how many frames are converted for it, never how many are taken off the
        # wire: a frame left unread is latency (see the loop).
        frame_interval = 1.0 / self._target_fps if self._target_fps > 0 else 0.0

        while current():
            ready, codec = self._wait_for_source()
            if not ready:
                self._health_state = CameraHealthState.RECONNECTING
                self._cpu_since = None           # nothing is decoded while it is away
                time.sleep(_READY_POLL_SECS)
                continue
            if not self._connect(codec):
                self._reconnect_count += 1
                self._health_state = CameraHealthState.RECONNECTING
                logger.warning("Reconnect camera=%s delay=%ss",
                               self.camera_id, reconnect_delay)
                time.sleep(reconnect_delay)
                reconnect_delay = min(reconnect_delay * 2,
                                      settings.max_reconnect_delay_secs)
                continue

            cap = self._capture                  # THIS generation's capture
            if not current():                    # abandoned while connecting
                self._release(cap, "abandoned")
                return
            reconnect_delay = settings.reconnect_delay_secs
            next_frame_time = time.perf_counter()
            logged_size = False        # announce the real resolution once per connect
            # Arm the stall watchdog from the connection instant, so "connected but
            # never delivered a first frame" is caught too, not just mid-stream stalls.
            self._last_frame_monotonic = time.monotonic()
            skip_window, skip_frames = time.monotonic(), 0
            self._connected_at = time.monotonic()
            # FFmpeg hands frames over strictly in order: every frame is taken
            # off the wire as it arrives (grab: decode only) and only those the
            # AI is given are converted (retrieve), so nothing waits unread.
            # GStreamer's appsink keeps only the newest frame by itself, so
            # there the loop just takes one when it is due.
            in_order = self._decoder == "ffmpeg"
            on_gpu = (self._decoder or "").startswith("hw-gst")
            lag = _LiveLag()

            while current() and cap is not None:
                if frame_interval and not in_order:
                    now = time.perf_counter()
                    if now < next_frame_time:
                        time.sleep(next_frame_time - now)
                    next_frame_time += frame_interval

                read_started = time.perf_counter()
                if in_order:
                    success, frame = cap.grab(), None
                else:
                    success, frame = cap.read()
                if not current():                        # abandoned during read()
                    break
                if time.perf_counter() - read_started > settings.read_timeout_secs:
                    logger.warning("Read timeout camera=%s", self.camera_id)
                    break
                if not success:
                    logger.warning("Read failure camera=%s", self.camera_id)
                    break
                self._last_frame_monotonic = time.monotonic()   # feed the watchdog

                if in_order:
                    now = time.monotonic()
                    self._behind = lag.update(now, cap.get(cv2.CAP_PROP_POS_MSEC) / 1000.0)
                    if lag.too_far(now):
                        logger.warning("camera=%s %.1fs behind live — the %s decoder takes "
                                       "fewer frames than the camera sends; reconnecting "
                                       "to catch up", self.camera_id, lag.behind,
                                       self._decoder)
                        break
                    if frame_interval:
                        now = time.perf_counter()
                        if now < next_frame_time:
                            continue                     # decoded; not due to the AI
                        next_frame_time = max(next_frame_time + frame_interval,
                                              now - frame_interval)
                    success, frame = cap.retrieve()
                    if not success:
                        logger.warning("Read failure camera=%s", self.camera_id)
                        break

                if not logged_size:
                    # What the AI is REALLY being fed. A camera configured with
                    # its sub-stream URL looks perfectly healthy on every other
                    # metric, so the resolution has to be said out loud.
                    logged_size = True
                    logger.info("camera=%s decoding %dx%d", self.camera_id,
                                frame.shape[1], frame.shape[0])

                self._frame_id += 1
                self._frames_captured += 1
                # Stamp on the ONE edge clock (common.clock, device-local and
                # tz-aware) — the same clock alerts/snapshots/recordings use and
                # that the camera OSD is NTP-disciplined to, so a frame's time
                # reads the same everywhere. This is the frame ARRIVAL instant;
                # the true CAPTURE instant is earlier by the (LAN, ~tens of ms)
                # transport delay, which is below one frame interval and cannot be
                # recovered from OpenCV (no RTP/RTCP capture time is exposed).
                self._last_frame_time = clock.now()
                self._update_fps()
                # The camera's reported rate is nominal: in low light it sends
                # far fewer frames (the C260: 25 -> ~7.6 fps at night), and a skip
                # learned from 25 then starved the AI at 3.8 fps (2026-09-24).
                # A skip that no longer feeds the AI is dropped for good. Only
                # the GPU decoder applies a skip: on the CPU a low rate is the
                # CPU's limit, not the camera's.
                skip_frames += 1
                span = time.monotonic() - skip_window
                if on_gpu and (self._decode_every or 1) > 1 and span >= _SKIP_CHECK_SECS:
                    if skip_frames / span < 0.9 * _ai_fps():
                        logger.warning("camera=%s delivers %.1f fps while decoding every %d "
                                       "frames (camera slowed down, e.g. low light) — "
                                       "decoding every frame from now on", self.camera_id,
                                       skip_frames / span, self._decode_every)
                        self._decode_every = 1
                        break
                    skip_window, skip_frames = time.monotonic(), 0
                # On the CPU stop-gap: back for the GPU decoder every
                # _SW_RETRY_SECS, but only once GStreamer may be tried again — a
                # reconnect that can only land on the CPU again buys nothing.
                if (self._cpu_since is not None
                        and time.monotonic() - self._gst_tried_at >= _SW_RETRY_SECS
                        and self._recent_hung_opens() < _MAX_HUNG_OPENS):
                    logger.warning("camera=%s decoding on the CPU (%s) — reconnecting to "
                                   "get the GPU decoder back", self.camera_id, self._decoder)
                    break
                self._frame_buffer.update(
                    camera_id=self.camera_id, frame=frame,
                    frame_id=self._frame_id, timestamp=self._last_frame_time,
                    fps=self.current_fps,
                )
                self._log_stats()

            if not current():                    # abandoned: clean up our own, leave
                self._release(cap, "abandoned")
                return
            self._frame_buffer.clear(self.camera_id)
            self._release(cap, "reconnect")
            self._capture = None
            self._reconnect_count += 1
            self._health_state = CameraHealthState.RECONNECTING

    # ---- metrics -------------------------------------------------------
    def _update_fps(self) -> None:
        with self._fps_lock:
            self._fps_counter += 1
            elapsed = time.perf_counter() - self._fps_window_start
            if elapsed >= 1.0:
                self._current_fps = self._fps_counter / elapsed
                self._fps_counter = 0
                self._fps_window_start = time.perf_counter()

    def _log_stats(self) -> None:
        if time.perf_counter() - self._stats_timestamp < 60:
            return
        logger.info("camera=%s fps=%.2f frames=%s reconnects=%s",
                    self.camera_id, self.current_fps,
                    self._frames_captured, self._reconnect_count)
        self._stats_timestamp = time.perf_counter()
