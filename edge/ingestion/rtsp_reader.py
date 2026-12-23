from __future__ import annotations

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

_OPEN_TIMEOUT_SECS = 20.0
_READY_POLL_SECS = 2.0
_SKIP_CHECK_SECS = 10.0
_MAX_HUNG_OPENS = 2
_SW_RETRY_SECS = 120.0


def _ai_fps() -> float:
    return max(settings.detection_fps, settings.pose_fps, 1.0)
_RELEASE_TIMEOUT_SECS = 3.0
_STOP_WAIT_SECS = 2.0
_MAX_STUCK_READS = 3


class RTSPReader:
    def __init__(
        self,
        camera: Camera,
        frame_buffer: FrameBuffer,
        source_url: str | None = None,
        target_fps: int | None = None,
    ) -> None:
        self._camera = camera
        self._frame_buffer = frame_buffer
        self._source_url = source_url or camera.rtsp_url
        self._target_fps = target_fps or settings.target_camera_fps
        self._via_mediamtx = source_url is not None
        self._mtx_path = (urlparse(self._source_url).path.lstrip("/")
                          if self._via_mediamtx else None)
        self._hung_opens: list[threading.Thread] = []
        self._was_ready: bool | None = None
        self._decode_every: int | None = None
        self._software = False

        self._capture: cv2.VideoCapture | None = None
        self._released_cap: cv2.VideoCapture | None = None
        self._release_lock = threading.Lock()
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
        self._last_frame_monotonic = 0.0
        self._health_state = CameraHealthState.OFFLINE
        self._connected_at: float | None = None

        self._fps_lock = threading.Lock()
        self._fps_counter = 0
        self._fps_window_start = time.perf_counter()
        self._current_fps = 0.0
        self._stats_timestamp = time.perf_counter()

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
        since = self._connected_at
        if since is None or self._health_state != CameraHealthState.RUNNING:
            return None
        return time.monotonic() - since

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._spawn_reader()
        self._watchdog_thread = threading.Thread(
            target=self._watchdog, daemon=True, name=f"rtsp-wd-{self.camera_id}")
        self._watchdog_thread.start()

    def _spawn_reader(self) -> None:
        self._thread = threading.Thread(
            target=self._run, args=(self._gen,), daemon=True,
            name=f"rtsp-{self.camera_id}-{self._gen}")
        self._thread.start()

    def stop(self) -> None:
        self._running = False
        self._gen += 1
        self._health_state = CameraHealthState.OFFLINE
        t = self._thread
        if t is not None and t is not threading.current_thread():
            t.join(_STOP_WAIT_SECS)
            if t.is_alive():
                logger.warning("camera=%s reader still inside read() at stop — it "
                               "releases its capture when the read returns",
                               self.camera_id)

    def _release(self, cap: cv2.VideoCapture | None, why: str) -> None:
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
            self._last_frame_monotonic = time.monotonic()
            self._abandon_stuck_read()

    def _abandon_stuck_read(self) -> None:
        stuck = self._thread
        self._stuck_reads = [t for t in self._stuck_reads if t.is_alive()]
        if stuck is not None and stuck.is_alive():
            self._stuck_reads.append(stuck)
        self._frame_buffer.clear(self.camera_id)
        self._gen += 1
        self._capture = None
        self._reconnect_count += 1
        self._health_state = CameraHealthState.RECONNECTING
        if len(self._stuck_reads) >= _MAX_STUCK_READS:
            self._request_restart()
            return
        self._spawn_reader()

    def _request_restart(self) -> None:
        if self._restart_asked:
            return
        self._restart_asked = True
        logger.error("camera=%s %d reads stuck inside the decoder — restarting the "
                     "service cleanly", self.camera_id, len(self._stuck_reads))
        try:
            os.kill(os.getpid(), signal.SIGUSR1)
        except (AttributeError, OSError, ValueError):
            logger.error("camera=%s clean restart unavailable here — the camera "
                         "stays off until the service restarts", self.camera_id)

    def join(self, timeout: float | None = None) -> None:
        if self._thread is not None:
            self._thread.join(timeout)

    def _gst_pipeline(self, codec: str, hw: bool) -> str:
        depay = ("rtph265depay ! h265parse" if codec == "h265"
                 else "rtph264depay ! h264parse")
        skip = self._decode_every or 1
        decode = (("nvv4l2decoder" + (f" drop-frame-interval={skip}" if skip > 1 else ""))
                  + " ! nvvidconv ! video/x-raw,format=BGRx"
                  if hw else
                  ("avdec_h265" if codec == "h265" else "avdec_h264")
                  + " ! videoconvert ! video/x-raw,format=BGR")
        return (
            f"rtspsrc location={self._source_url} protocols=tcp "
            f"latency={int(settings.rtsp_latency_ms)} ! "
            f"{depay} ! {decode} ! "
            f"appsink drop=true max-buffers=1 sync=false"
        )

    def _open(self, name: str, pipeline: str | None) -> cv2.VideoCapture | None:
        box: dict = {}
        lock = threading.Lock()
        done = threading.Event()

        def work() -> None:
            cap = None
            try:
                if pipeline is None:
                    cap = cv2.VideoCapture(self._source_url)
                    cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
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
        self._hung_opens.append(t)
        logger.error("camera=%s open via %s HUNG for %.0fs — abandoned; the reader "
                     "carries on", self.camera_id, name, _OPEN_TIMEOUT_SECS)
        return None

    def _connect(self, codec: str | None = None) -> bool:
        self._health_state = CameraHealthState.CONNECTING
        self._connected_at = None
        os.environ["OPENCV_FFMPEG_CAPTURE_OPTIONS"] = "rtsp_transport;tcp"

        codecs = [codec] if codec else ["h264", "h265"]
        self._hung_opens = [t for t in self._hung_opens if t.is_alive()]
        gst_ok = len(self._hung_opens) < _MAX_HUNG_OPENS
        attempts: list[tuple[str, str | None]] = []
        if settings.is_production and gst_ok:
            attempts += [(f"hw-gst-{c}", self._gst_pipeline(c, hw=True)) for c in codecs]
            attempts += [(f"sw-gst-{c}", self._gst_pipeline(c, hw=False)) for c in codecs]
        attempts.append(("ffmpeg", None))

        for name, pipeline in attempts:
            cap = self._open(name, pipeline)
            if cap is not None and cap.isOpened():
                if name.startswith("hw-gst") and self._learn_decode_skip(cap):
                    self._release(cap, "decode skip")
                    return self._connect(codec)
                self._capture = cap
                self._software = name == "ffmpeg" and settings.is_production
                self._health_state = CameraHealthState.RUNNING
                logger.info("Connected camera=%s via %s (%s)", self.camera_id, name,
                            "mediamtx" if self._via_mediamtx else "direct")
                return True
            if cap is not None:
                cap.release()
                logger.warning("Open via %s failed camera=%s", name, self.camera_id)
        return False

    def _learn_decode_skip(self, cap: cv2.VideoCapture) -> bool:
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

    def _run(self, gen: int = 0) -> None:
        def current() -> bool:
            return self._running and self._gen == gen

        reconnect_delay = settings.reconnect_delay_secs
        frame_interval = 1.0 / self._target_fps if self._target_fps > 0 else 0.0

        while current():
            ready, codec = self._wait_for_source()
            if not ready:
                self._health_state = CameraHealthState.RECONNECTING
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

            cap = self._capture
            if not current():
                self._release(cap, "abandoned")
                return
            reconnect_delay = settings.reconnect_delay_secs
            next_frame_time = time.perf_counter()
            logged_size = False
            self._last_frame_monotonic = time.monotonic()
            skip_window, skip_frames = time.monotonic(), 0
            connected_at = time.monotonic()
            self._connected_at = connected_at

            while current() and cap is not None:
                if frame_interval:
                    now = time.perf_counter()
                    if now < next_frame_time:
                        time.sleep(next_frame_time - now)
                    next_frame_time += frame_interval

                read_started = time.perf_counter()
                success, frame = cap.read()
                if not current():
                    break
                if time.perf_counter() - read_started > settings.read_timeout_secs:
                    logger.warning("Read timeout camera=%s", self.camera_id)
                    break
                if not success:
                    logger.warning("Read failure camera=%s", self.camera_id)
                    break

                if not logged_size:
                    logged_size = True
                    logger.info("camera=%s decoding %dx%d", self.camera_id,
                                frame.shape[1], frame.shape[0])

                self._frame_id += 1
                self._frames_captured += 1
                self._last_frame_time = clock.now()
                self._last_frame_monotonic = time.monotonic()
                self._update_fps()
                skip_frames += 1
                span = time.monotonic() - skip_window
                if (self._decode_every or 1) > 1 and span >= _SKIP_CHECK_SECS:
                    if skip_frames / span < 0.9 * _ai_fps():
                        logger.warning("camera=%s delivers %.1f fps while decoding every %d "
                                       "frames (camera slowed down, e.g. low light) — "
                                       "decoding every frame from now on", self.camera_id,
                                       skip_frames / span, self._decode_every)
                        self._decode_every = 1
                        break
                    skip_window, skip_frames = time.monotonic(), 0
                if self._software and time.monotonic() - connected_at >= _SW_RETRY_SECS:
                    logger.warning("camera=%s on software decoding for %.0fs — "
                                   "reconnecting to get the hardware decoder back",
                                   self.camera_id, _SW_RETRY_SECS)
                    break
                self._frame_buffer.update(
                    camera_id=self.camera_id, frame=frame,
                    frame_id=self._frame_id, timestamp=self._last_frame_time,
                    fps=self.current_fps,
                )
                self._log_stats()

            if not current():
                self._release(cap, "abandoned")
                return
            self._frame_buffer.clear(self.camera_id)
            self._release(cap, "reconnect")
            self._capture = None
            self._reconnect_count += 1
            self._health_state = CameraHealthState.RECONNECTING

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
