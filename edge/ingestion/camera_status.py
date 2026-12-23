from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from enum import Enum


class CameraHealthState(str, Enum):
    CONNECTING = "connecting"

    RUNNING = "running"

    RECONNECTING = "reconnecting"

    OFFLINE = "offline"

    ERROR = "error"


@dataclass(slots=True)
class CameraStatus:

    camera_id: str

    camera_name: str

    room_name: str

    is_running: bool

    health_state: CameraHealthState

    frames_captured: int

    reconnect_count: int

    last_frame_time: datetime | None
    current_fps: float = 0.0

    frame_width: int = 0
    frame_height: int = 0
    connected_secs: float | None = None

    @property
    def is_stale(self) -> bool:

        return self.health_state not in (
            CameraHealthState.RUNNING,
            CameraHealthState.CONNECTING
        )


SUBSTREAM_MAX_HEIGHT = 720


def substream_warning(camera_id: str, width: int, height: int) -> str | None:
    if not (width and height) or height > SUBSTREAM_MAX_HEIGHT:
        return None
    return (f"{camera_id}: streaming only {width}x{height} — check its rtsp_url "
            f"points at the camera's MAIN profile, not a sub-stream")


def codec_warning(camera_id: str, codec: str | None) -> str | None:
    if not codec or codec.lower() == "h264":
        return None
    return (f"{camera_id}: streaming {codec.upper()} — no browser can play it, so "
            f"live view is black (its recordings play only on a PC). Set this "
            f"camera's main profile to H.264.")
