import re

from pydantic import BaseModel, model_validator

FILE_EXCLUDE = {"camera_id", "camera_name"}


def room_id(room_name: str) -> str:
    return re.sub(r"[^A-Z0-9]+", "_", (room_name or "").upper()).strip("_") or "CAM"


class Camera(BaseModel):
    room_name: str

    rtsp_url: str

    device_label: str = ""

    manufacturer: str = ""
    model: str = ""
    serial: str = ""
    firmware: str = ""
    hardware_id: str = ""

    ai_rtsp_url: str = ""
    ai_profile_token: str | None = None

    record_rtsp_url: str = ""

    onvif_xaddr: str | None = None
    onvif_username: str | None = None
    onvif_password: str | None = None
    onvif_profile_token: str | None = None
    onvif_ptz_token: str | None = None
    ptz_supported: bool = False

    is_enabled: bool = True

    webrtc_url: str = ""
    hls_url: str = ""

    camera_id: str = ""
    camera_name: str = ""

    @model_validator(mode="after")
    def _derive_identity(self):
        if not (self.camera_id or "").strip():
            self.camera_id = room_id(self.room_name)
        if not (self.camera_name or "").strip():
            self.camera_name = self.room_name
        self.record_rtsp_url = ""
        return self
