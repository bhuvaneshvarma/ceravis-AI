from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings
from pydantic_settings import SettingsConfigDict

APP_DIR = Path(__file__).resolve().parents[1]

_PATH_FIELDS = (
    "mediamtx_cert_dir", "record_dir", "sqlite_path", "events_dir",
    "detection_model_path", "pose_model_path",
)

def _version() -> str:
    try:
        return (APP_DIR / "VERSION").read_text(encoding="utf-8").strip() or "0.0.0"
    except OSError:
        return "0.0.0"

def resolve_path(path: str | Path) -> Path:
    p = Path(path)
    return p if p.is_absolute() else APP_DIR / p

def layout_value(key: str, default: str) -> str:
    path = Path(os.environ.get("CERAVIS_LAYOUT_FILE") or "/etc/ceravis/layout.env")
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except (OSError, UnicodeDecodeError):
        return default
    for line in lines:
        name, sep, value = line.partition("=")
        if sep and name.strip() == key:
            return value.strip().strip('"') or default
    return default

class Settings(BaseSettings):
    app_name: str = "CERAVIS"
    app_version: str = _version()
    environment: str = "development"
    is_production: bool = False
    log_level: str = "INFO"

    ui_session_idle_minutes: int = 15
    ui_session_max_hours: float = 12.0
    api_docs_enabled: bool = False
    cors_allow_origins: str = ""

    thermal_warn_c: float = 85.0
    system_load_log_secs: float = 60.0

    target_camera_fps: float = 15.0
    read_timeout_secs: float = 3.0
    reconnect_delay_secs: float = 5.0
    max_reconnect_delay_secs: float = 30.0
    frame_stale_secs: float = 5.0
    camera_stall_reconnect_secs: float = 8.0

    mediamtx_binary: str = "/usr/local/bin/mediamtx"
    mediamtx_rtsp_port: int = 8554
    mediamtx_api_port: int = 9997
    mediamtx_webrtc_port: int = 8889
    mediamtx_webrtc_udp_port: int = 8189
    mediamtx_cert_dir: str = "data/certs"
    camera_preferred_height: int = 1080
    mediamtx_stun_server: str = ""
    rtsp_latency_ms: int = 0

    record_enabled: bool = True
    record_dir: str = "data/recordings"
    record_segment_secs: int = 15
    record_retention_hours: int = 12
    record_post_roll_secs: float = 30.0
    record_poll_secs: float = 0.5
    record_min_person_area_frac: float = 0.010
    record_start_confirm_polls: int = 3
    record_start_window_polls: int = 4
    record_proof_frames: bool = True
    ignore_zone_min_inside: float = 1.0
    ignore_zone_keywords: str = "ignore,exclude,tv,television,screen,monitor,photo,poster,mirror"
    record_audio: bool = True
    ffmpeg_binary: str = "ffmpeg"

    fall_clip_enabled: bool = True
    fall_clip_pre_secs: float = 15.0
    fall_clip_post_secs: float = 15.0
    fall_clip_cooldown_secs: float = 60.0

    talkback_enabled: bool = False
    talkback_port: int = 8800
    talkback_timeout_secs: float = 8.0
    talkback_mode: str = "aec"
    talkback_line_always: bool = True
    talkback_line_keepalive_secs: float = 0.0
    talkback_floor_hold_secs: float = 5.0
    talkback_mic_gain: float = 1.0

    onvif_discovery_secs: float = 4.0
    onvif_unicast_fallback: bool = True
    edge_id: str = ""
    access_tokens: Literal["off", "optional", "required"] = "optional"
    ptz_max_move_ms: int = 2000

    hotspot_interface: str = ""
    hotspot_connection_name: str = "ceravis-hotspot"

    detection_weights: str = "yolo26m.pt"
    detection_model_path: str = "models/detection/yolo26m.engine"
    detection_confidence_threshold: float = 0.45
    night_detection_confidence_threshold: float = 0.45
    detection_input_size: int = 640
    letterbox_interpolation: str = "linear"
    detection_fps: float = 10.0
    detection_max_batch: int = 4
    detection_idle_fps: float = 2.0
    detection_active_hold_secs: float = 10.0

    pose_weights: str = "yolo26m-pose.pt"
    pose_model_path: str = "models/pose/yolo26m-pose.engine"
    pose_input_size: int = 640
    pose_confidence_threshold: float = 0.35
    pose_fps: float = 12.0
    pose_person_fps: float = 6.0
    pose_crop_min_scale: float = 3.0
    pose_crop_padding_frac: float = 0.25
    pose_match_min_iou: float = 0.2

    person_motion_snapshots_enabled: bool = True
    person_motion_gather_secs: float = 5.0
    person_motion_interval_secs: float = 60.0

    tracker_high_thresh: float = 0.5
    tracker_low_thresh: float = 0.1
    tracker_new_track_thresh: float = 0.6
    tracker_persist_frames: int = 5
    tracker_lost_secs: float = 2.0
    tracker_match_thresh: float = 0.8
    tracker_continue_low: bool = True
    tracker_down_reach: bool = True
    tracker_down_lost_secs: float = 6.0

    illumination_enabled: bool = True
    illumination_poll_secs: float = 1.0
    illumination_ir_max_chroma: float = 3.0
    illumination_color_min_chroma: float = 6.0
    illumination_confirm_samples: int = 3
    illumination_onvif: bool = True
    illumination_onvif_poll_secs: float = 300.0
    illumination_onvif_recheck_secs: float = 3600.0

    walking_motion_window_secs: float = 1.5
    walking_motion_body_fraction: float = 0.6
    walking_confirm_frames: int = 3
    walking_min_pixels: float = 12.0
    posture_transition_head_frac: float = 0.15
    posture_transition_confirm_frames: int = 3
    posture_truncation_margin_frac: float = 0.05
    posture_occluded_sit_head_frac: float = 0.20
    posture_occluded_hip_frac: float = 0.20
    posture_recede_shrink_frac: float = 0.15
    posture_commit_frames: int = 2
    posture_sit_thigh_shin_max: float = 0.85
    posture_sit_max_knee_deg: float = 172.0
    posture_hidden_sit_secs: float = 5.0
    posture_own_sit_head_drop: float = 0.5
    posture_own_sit_hip_drop: float = 0.1
    posture_own_sit_secs: float = 0.5
    posture_own_stand_head_frac: float = 0.3
    posture_own_ref_secs: float = 5.0
    posture_hidden_sit_max_move: float = 0.3
    posture_hidden_sit_max_torso_deg: float = 45.0
    posture_hidden_walk_travel: float = 1.0
    posture_confirm_secs: float = 0.4
    posture_event_dwell_secs: float = 3.0
    posture_event_gap_secs: float = 10.0
    fall_torso_angle_deg: float = 60.0
    fall_confirmation_frames: int = 3
    fall_confirm_secs: float = 0.4
    fall_cooldown_secs: float = 30.0
    fall_angle_hysteresis_deg: float = 15.0
    fall_hold_secs: float = 2.0
    fall_min_hip_drop: float = 0.5
    fall_descent_window_secs: float = 4.0
    fall_hip_peak_quantile: float = 0.2
    fall_head_low_secs: float = 2.0
    fall_upright_head_frac: float = 0.5
    fall_upright_recent_secs: float = 10.0
    fall_floor_drop: float = 1.3
    fall_floor_secs: float = 1.0
    fall_floor_ref_secs: float = 15.0
    fall_slump_secs: float = 5.0
    fall_lying_legs_drop: float = 0.8
    fall_lying_shin_drop: float = 0.5
    fall_lying_secs: float = 1.0
    fall_vanish_secs: float = 1.5
    fall_vanish_down_secs: float = 1.0
    fall_vanish_lost_secs: float = 1.0
    fall_vanish_reborn_secs: float = 5.0
    fall_vanish_reborn_head_frac: float = 0.25

    data_dir: str = Field(default_factory=lambda: layout_value("CERAVIS_DATA_DIR", "data"))
    sqlite_path: str = "data/ceravis.db"

    events_dir: str = "data/events"
    event_snapshot_quality: int = 80
    event_snapshot_max_px: int = 1920
    event_retention_days: int = 14
    rest_zone_keywords: str = "bed,couch,sofa,recliner"
    rest_lying_max_drop: float = 1.0
    fall_landing_window_secs: float = 0.5
    fall_landing_drop: float = 0.25
    room_transition_max_gap_secs: float = 120.0

    system_alerts_enabled: bool = True
    system_blind_secs: float = 60.0

    ceravis_api_base_url: str = "https://app.ceravishealth.in/ch"
    ceravis_api_key: str = ""
    camera_username: str = ""
    camera_password: str = ""
    tapo_password: str = ""
    fms_hmac_secret: str = ""
    ceravis_api_require_signed_replies: bool = False
    ceravis_api_data_calls_api_key: bool = False
    ceravis_api_timeout_secs: float = 20.0
    ceravis_api_clip_timeout_secs: float = 45.0
    device_stream_base: str = ""
    cloud_alert_event_types: str = "fall,no_motion"
    cloud_alert_severities: str = "critical,warning"
    cloud_snapshot_event_types: str = (
        "standing_up,sitting_down,walking_started,walking_stopped,"
        "no_motion_snapshot,no_transition_snapshot,"
        "area_transition,room_transition,"
        "person_motion_snapshot,lying_down")

    status_heartbeat_url: str = ""
    status_heartbeat_interval_secs: float = 60.0

    reboot_scheduled_enabled: bool = True
    reboot_window_start_hour: int = 3
    reboot_min_uptime_secs: float = 600.0
    reboot_interval_days: float = 7.0
    refresh_cameras: bool = True
    refresh_camera_ready_timeout_secs: float = 150.0
    reboot_defer_on_pending_alerts: bool = True
    reboot_max_attempts: int = 5
    reboot_lockout_secs: float = 300.0
    reboot_delay_secs: float = 3.0
    reboot_command: str = "sudo -n /bin/systemctl reboot"

    outbox_window_secs: float = 172800.0
    outbox_max_items: int = 5000
    outbox_max_blob_mb: float = 1024.0
    outbox_backoff_base_secs: float = 2.0
    outbox_backoff_max_secs: float = 30.0
    outbox_poll_secs: float = 30.0
    outbox_history_secs: float = 21600.0
    outbox_overload_pause_max_secs: float = 60.0
    outbox_overload_pause_max_urgent_secs: float = 5.0
    outbox_bulk_min_interval_secs: float = 1.0
    outbox_rejected_backoff_max_secs: float = 1800.0
    outbox_rejected_pause_max_secs: float = 600.0

    stillness_window_secs: float = 3600.0
    stillness_burst_interval_secs: float = 60.0
    stillness_burst_count: int = 15
    pose_move_frac: float = 0.15

    pose_still_window: int = 5
    pose_still_min_conf: float = 0.35
    pose_still_conf_weight: float = 2.0
    pose_still_min_joints: int = 3
    pose_still_scale_bbox_frac: float = 0.25
    pixel_still_enabled: bool = True
    pixel_still_size: int = 32
    pixel_still_pad_frac: float = 0.10
    pixel_still_min_roi_px: int = 24
    pixel_move_thresh: float = 0.0030
    pixel_move_ratio: float = 3.0
    pixel_noise_window: int = 120
    pixel_noise_min_samples: int = 20
    motion_confirm_m: int = 2
    motion_confirm_n: int = 3

    device_id: str = ""

    models_dir: str = Field(default_factory=lambda: layout_value("CERAVIS_MODELS_DIR", "models"))

    model_config = SettingsConfigDict(
        env_file=str(APP_DIR / "infra" / "env" / "jetson.env"),
        env_file_encoding="utf-8",
        secrets_dir=os.environ.get("CREDENTIALS_DIRECTORY") or None,
        case_sensitive=False,
        extra="ignore",
    )

    @model_validator(mode="after")
    def _anchor(self) -> "Settings":
        data = resolve_path(self.data_dir)
        models = resolve_path(self.models_dir)
        self.data_dir, self.models_dir = str(data), str(models)
        roots = {"data": data, "models": models}
        for name in _PATH_FIELDS:
            value = getattr(self, name)
            if not value or Path(value).is_absolute():
                continue
            head, _, rest = value.replace("\\", "/").partition("/")
            setattr(self, name, str(roots[head] / rest if head in roots and rest
                                    else resolve_path(value)))
        if not self.device_id:
            from common.device_identity import identity
            self.device_id = identity().name
        return self

    @property
    def data_path(self) -> Path:
        return Path(self.data_dir)

@lru_cache
def get_settings() -> Settings:
    return Settings()

settings = get_settings()
