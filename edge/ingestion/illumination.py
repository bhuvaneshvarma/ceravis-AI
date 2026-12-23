from __future__ import annotations

import logging
import threading
import time
from dataclasses import dataclass, replace
from enum import Enum

import numpy as np

from common import clock
from config.settings import settings

try:
    import cv2
    _HAVE_CV2 = True
except ImportError:                                  # pragma: no cover
    cv2 = None                                       # type: ignore
    _HAVE_CV2 = False


logger = logging.getLogger("illumination")


class Modality(str, Enum):
    COLOR = "color"
    IR = "ir"


@dataclass(frozen=True, slots=True)
class SceneLight:
    modality: Modality
    epoch: int
    since: str
    chroma: float | None
    luma: float | None
    onvif_ir_cut: str | None
    decided_by: str

    def describe(self) -> dict:
        return {
            "modality": self.modality.value,
            "night_vision": self.modality is Modality.IR,
            "since": self.since,
            "chroma": None if self.chroma is None else round(self.chroma, 2),
            "luma": None if self.luma is None else round(self.luma, 1),
            "onvif_ir_cut": self.onvif_ir_cut,
            "decided_by": self.decided_by,
        }


_MEASURE_WIDTH = 160
_MIN_LUMA_STD = 8.0
_MAX_MIDGREY_FRAC = 0.5


def measure(img: np.ndarray | None) -> tuple[float | None, float | None]:
    if img is None or img.size == 0 or not _HAVE_CV2:
        return None, None
    if img.ndim == 2 or img.shape[2] == 1:
        return 0.0, float(np.mean(img))
    h, w = img.shape[:2]
    if w > _MEASURE_WIDTH:
        img = cv2.resize(img, (_MEASURE_WIDTH, max(1, int(h * _MEASURE_WIDTH / w))),
                         interpolation=cv2.INTER_AREA)
    ycc = cv2.cvtColor(np.ascontiguousarray(img[..., :3]), cv2.COLOR_BGR2YCrCb).reshape(-1, 3).astype(np.float32)
    y = ycc[:, 0]
    luma = float(np.mean(y))
    midgrey = np.abs(ycc - 128.0).max(axis=1) <= 3.0
    if float(np.std(y)) < _MIN_LUMA_STD or float(np.mean(midgrey)) > _MAX_MIDGREY_FRAC:
        return None, luma
    usable = (y > 20.0) & (y < 235.0)
    if int(np.count_nonzero(usable)) < max(16, usable.size // 20):
        return None, luma
    cr, cb = ycc[usable, 1], ycc[usable, 2]
    var = np.abs(cr - np.median(cr)) + np.abs(cb - np.median(cb))
    return float(np.percentile(var, 90.0)), luma


def vote(chroma: float | None, onvif_ir_cut: str | None
         ) -> tuple[Modality | None, str]:
    if chroma is not None:
        if chroma <= settings.illumination_ir_max_chroma:
            return Modality.IR, "image"
        if chroma >= settings.illumination_color_min_chroma:
            return Modality.COLOR, "image"
    if onvif_ir_cut == "OFF":
        return Modality.IR, "camera"
    if onvif_ir_cut == "ON":
        return Modality.COLOR, "camera"
    return None, ""


class _Tracker:
    __slots__ = ("state", "pending", "streak", "onvif")

    def __init__(self) -> None:
        self.state: SceneLight | None = None
        self.pending: Modality | None = None
        self.streak = 0
        self.onvif: str | None = None

    def feed(self, chroma: float | None, luma: float | None
             ) -> SceneLight | None:
        v, why = vote(chroma, self.onvif)
        cur = self.state
        if cur is None:
            if v is None:
                return None
            self.state = SceneLight(v, 1, clock.now_iso(), chroma, luma,
                                    self.onvif, why)
            return self.state
        self.state = replace(cur, chroma=chroma, luma=luma, onvif_ir_cut=self.onvif)
        if v is None or v is cur.modality:
            self.pending, self.streak = None, 0
            return None
        if v is not self.pending:
            self.pending, self.streak = v, 0
        self.streak += 1
        if self.streak < max(1, settings.illumination_confirm_samples):
            return None
        self.pending, self.streak = None, 0
        self.state = SceneLight(v, cur.epoch + 1, clock.now_iso(), chroma, luma,
                                self.onvif, why)
        return self.state


_lock = threading.RLock()
_cams: dict[str, _Tracker] = {}


def observe(camera_id: str, frame: np.ndarray | None) -> SceneLight | None:
    chroma, luma = measure(frame)
    with _lock:
        changed = _cams.setdefault(camera_id, _Tracker()).feed(chroma, luma)
    if changed is not None:
        logger.info("%s: %s (by %s — colour variation %s, luma %s, ONVIF "
                    "IrCutFilter %s)", camera_id,
                    "NIGHT VISION (infrared)" if changed.modality is Modality.IR
                    else "colour", changed.decided_by,
                    "n/a" if chroma is None else f"{chroma:.1f}",
                    "n/a" if luma is None else f"{luma:.0f}",
                    changed.onvif_ir_cut or "not reported")
    return changed


def set_onvif_ir_cut(camera_id: str, mode: str | None) -> None:
    with _lock:
        _cams.setdefault(camera_id, _Tracker()).onvif = mode


def state(camera_id: str) -> SceneLight | None:
    with _lock:
        t = _cams.get(camera_id)
        return t.state if t is not None else None


def modality(camera_id: str) -> Modality:
    s = state(camera_id)
    return s.modality if s is not None else Modality.COLOR


def is_ir(camera_id: str) -> bool:
    return modality(camera_id) is Modality.IR


def epoch(camera_id: str) -> int:
    s = state(camera_id)
    return s.epoch if s is not None else 0


def describe(camera_id: str) -> dict:
    s = state(camera_id)
    if s is not None:
        return s.describe()
    return {"modality": Modality.COLOR.value, "night_vision": False, "since": None,
            "chroma": None, "luma": None, "onvif_ir_cut": None,
            "decided_by": "default"}


def reset() -> None:
    with _lock:
        _cams.clear()


class IlluminationMonitor:
    def __init__(self, frame_buffer) -> None:
        self._frames = frame_buffer
        self._last_frame: dict[str, int] = {}
        self._onvif_next: dict[str, float] = {}
        self._onvif_seen: dict[str, str | None] = {}
        self._running = False
        self._threads: list[threading.Thread] = []

    def start(self) -> None:
        if self._running:
            return
        self._running = True
        self._threads = [threading.Thread(target=self._frames_loop, daemon=True,
                                          name="illumination")]
        if settings.illumination_onvif:
            self._threads.append(threading.Thread(
                target=self._onvif_loop, daemon=True, name="illumination-onvif"))
        for t in self._threads:
            t.start()
        logger.info("Night-vision monitor started (image%s)",
                    " + ONVIF IrCutFilter" if settings.illumination_onvif else "")

    def stop(self) -> None:
        self._running = False

    def join(self, timeout: float | None = None) -> None:
        for t in self._threads:
            t.join(timeout)

    def _frames_loop(self) -> None:
        interval = max(0.2, settings.illumination_poll_secs)
        while self._running:
            t0 = time.perf_counter()
            try:
                for cam, fd in self._frames.get_all_latest().items():
                    if self._last_frame.get(cam) == fd.frame_id:
                        continue
                    self._last_frame[cam] = fd.frame_id
                    observe(cam, fd.image)
            except Exception:
                logger.exception("illumination sample failed")
            sleep = interval - (time.perf_counter() - t0)
            if sleep > 0:
                time.sleep(sleep)

    def _onvif_loop(self) -> None:
        while self._running:
            try:
                self._poll_onvif()
            except Exception:
                logger.exception("illumination ONVIF poll failed")
            for _ in range(10):
                if not self._running:
                    return
                time.sleep(1.0)

    def _poll_onvif(self) -> None:
        from config.camera_config import CameraConfig
        from onvif.client import OnvifCamera
        from onvif.soap import OnvifError
        now = time.monotonic()
        for cam in CameraConfig().get_enabled():
            if not cam.onvif_xaddr or now < self._onvif_next.get(cam.camera_id, 0.0):
                continue
            try:
                mode = OnvifCamera(cam.onvif_xaddr, cam.onvif_username or "",
                                   cam.onvif_password or "").ir_cut_filter()
            except OnvifError as exc:
                logger.debug("%s: IrCutFilter read failed: %s", cam.camera_id, exc)
                mode, wait = None, settings.illumination_onvif_poll_secs
            else:
                wait = (settings.illumination_onvif_poll_secs if mode
                        else settings.illumination_onvif_recheck_secs)
            if (cam.camera_id not in self._onvif_seen
                    or self._onvif_seen[cam.camera_id] != mode):
                logger.info("%s: ONVIF IrCutFilter = %s", cam.camera_id,
                            mode or "not reported (the image decides)")
                self._onvif_seen[cam.camera_id] = mode
            set_onvif_ir_cut(cam.camera_id, mode)
            self._onvif_next[cam.camera_id] = now + wait
