from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings
from pydantic_settings import SettingsConfigDict

# The edge/ app folder (this file is edge/config/settings.py).
APP_DIR = Path(__file__).resolve().parents[1]

# The settings that hold a file or folder location; _anchor makes each absolute.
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
    """An absolute path: as given if absolute, else under the edge/ app folder.
    The one place a relative location is anchored."""
    p = Path(path)
    return p if p.is_absolute() else APP_DIR / p

def layout_value(key: str, default: str) -> str:
    """One value from the device's layout file, /etc/ceravis/layout.env — the
    ONE description of where this install keeps its data and engines, written
    by the installer and read by every setup script too (setup/lib.sh). It is
    how a tool run by hand (set_reboot_password.py, tools/*) finds the same
    folders as the service. Read as KEY=value data; absent or empty = default.
    CERAVIS_LAYOUT_FILE points elsewhere (tests)."""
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
    """
    Global settings — loaded from infra/env/jetson.env.
    Everything tunable is here; env vars override these defaults.
    """

    # ---- Application -------------------------------------------------
    app_name: str = "CERAVIS"
    # The release version — edge/VERSION, the one place it is written (the
    # release bundle, the status page and the heartbeat all read it).
    app_version: str = _version()
    environment: str = "development"
    is_production: bool = False
    log_level: str = "INFO"

    # ---- Web sign-in (api/auth) -------------------------------------
    # A browser is signed out after this many minutes without a click or key
    # press (0 = never). Every device: 15; the bench alone sets 720 (12 hours)
    # in its own systemd drop-in, never in git (owner, 2026-12-14).
    ui_session_idle_minutes: int = 15
    # No sign-in lasts longer than this, idle limit or not.
    ui_session_max_hours: float = 12.0
    # FastAPI's /docs and /openapi.json list every endpoint — off unless asked.
    api_docs_enabled: bool = False
    # Other web origins allowed to call this API from a browser (comma list).
    # Empty = the app server's and the fleet domain's origins only. The device's
    # own pages are same-origin and need nothing here.
    cors_allow_origins: str = ""

    # ---- Board health (monitoring/system_monitor) ---------------------
    # Warn when the hottest sensor (junction, CPU or GPU) reaches this. The
    # Orin slows itself near 99 °C; the warning comes early enough to act.
    thermal_warn_c: float = 85.0
    # One journal line ("load: cpu=.. gpu=.. | detection=../s pose=../s") this
    # often: the device's own history of how hard it worked. 0 = never.
    system_load_log_secs: float = 60.0

    # ---- Ingestion (RTSP) -------------------------------------------
    # This is the AI's frame path and nothing else's — no viewer is ever served
    # from it (live video comes straight off MediaMTX over WebRTC), so every
    # setting here is tuned purely for getting the freshest possible frame to
    # YOLO. Capture rate is decoupled from inference: the frame buffer keeps only
    # the latest frame, so each consumer (detection/pose) samples the
    # newest frame at ITS own rate. 0 = uncapped (drain at the camera's native
    # rate); any positive value is a ceiling on how often we decode.
    #
    # 15 fps: a deliberate ceiling, NOT a limitation. Nothing samples this buffer
    # faster than pose (12 fps); detection and tracking take 10, rules 1.
    # Uncapped, the reader decoded the camera's full native rate (~20-25 fps) and
    # colour-converted every frame to BGR — at 4K that is a 25 MB frame, so ~500
    # MB/s per camera of NVDEC + memory-bus traffic, HALF of which was overwritten
    # unread. 15 leaves every consumer a frame at most 66 ms old (well inside one
    # of its own intervals) and hands the saved bandwidth back to inference.
    # Raise it only if a consumer above is ever tuned past 15 fps.
    target_camera_fps: float = 15.0
    read_timeout_secs: float = 3.0
    reconnect_delay_secs: float = 5.0
    max_reconnect_delay_secs: float = 30.0
    frame_stale_secs: float = 5.0
    # Self-healing watchdog: if a reader that is RUNNING delivers NO frame for
    # this long, its loopback session has silently stalled (cv2.read() blocked
    # with no error while MediaMTX still serves the path to live view) — the
    # watchdog releases the capture to force a reconnect, so the AI recovers with
    # no manual restart. Comfortably above one frame interval at any real fps.
    camera_stall_reconnect_secs: float = 8.0

    # ---- MediaMTX (media backbone) -----------------------------------
    # MediaMTX is supervised as a CHILD of this process (one systemd service).
    # It connects to each camera exactly ONCE and fans the compressed stream
    # out to every consumer without re-encoding: the AI pipeline (local RTSP),
    # the browser/cloud (WebRTC), and the disk recorder
    # (person-triggered fMP4 segments). If the binary is missing the app falls
    # back to reading cameras directly (dev machines / degraded mode).
    mediamtx_binary: str = "/usr/local/bin/mediamtx"
    mediamtx_rtsp_port: int = 8554         # local restream the AI reads
    mediamtx_api_port: int = 9997          # control API (localhost only)
    mediamtx_webrtc_port: int = 8889       # WebRTC signaling (WHEP) — the tunneled port
    # Fixed UDP port MediaMTX gathers WebRTC MEDIA on. The hybrid CCTV model:
    # signaling is TCP (WHEP over the frp tunnel), the video itself is UDP and
    # peer-to-peer. Keeping ONE fixed port stable lets STUN hole-punch it for
    # off-LAN viewers. It carries media DIRECTLY (never through the cloud), so it
    # is NOT tunneled by frp — it just has to be reachable from the home NAT.
    mediamtx_webrtc_udp_port: int = 8189
    mediamtx_cert_dir: str = "data/certs"  # server.crt/server.key (installer generates)
    # The resolution VIEWERS get, decided ONCE at registration: the wizard picks
    # the H.264 profile NEAREST this height and stores its RTSP URL. Nothing on
    # the camera is ever rewritten — we choose among what it already offers.
    #
    # "Nearest", not "largest at or below": a camera offering 1440p and 360p,
    # asked for 1080p, must give 1440p. The at-or-below rule hands back 360p and
    # silently destroys the picture.
    #
    # H.264 is not negotiable for this stream — it feeds the public live links,
    # the /ui tiles and the recordings, and no browser decodes HEVC over WebRTC.
    # Where a camera's BIGGEST stream is HEVC, the AI separately reads that one
    # (Camera.ai_rtsp_url) so tracking keeps its reach; see
    # onvif.client.recommend_streams for when that second pull happens at all.
    camera_preferred_height: int = 1080
    # Optional STUN server so MediaMTX advertises the device's PUBLIC address in
    # WebRTC ICE — needed for remote (off-LAN) live view via the cloud/ tunnel
    # (Option B). Empty = LAN-only (default: remote access OFF, zero change). A
    # public STUN is free and carries NO media (that stays P2P), e.g.
    # stun:stun.l.google.com:19302. Removing remote access = clear this again.
    mediamtx_stun_server: str = ""
    # Jitterbuffer depth for the AI's localhost RTSP pull (ms). 0 = NO BUFFER,
    # and that is correct here: the link is loopback interleaved TCP, which
    # delivers every packet, in order, with no loss — there is no jitter to
    # absorb, so any value above zero is pure added delay between the camera and
    # YOLO. (MediaMTX already absorbed the real network jitter on the camera
    # side; reassembly happens there, not here.) Raise it ONLY if a future
    # source is genuinely lossy — for a loopback pull it should stay 0.
    rtsp_latency_ms: int = 0

    # ---- Recording (person-triggered, the camera's native main stream) ----
    # Records ONLY while YOLO sees a person on that camera (+ post-roll), and
    # records the camera's MAIN stream — the one connection MediaMTX already
    # holds for live view and the AI. Remux only (the Orin Nano has no hardware
    # encoder, so re-encoding on the device is off the table), which means
    # footage is full native quality at zero extra camera bandwidth and zero
    # extra CPU. Disk is bounded by person-triggering plus the rolling window
    # below, not by degrading the picture. There is deliberately no sub-stream
    # option: a second pull on a WiFi camera steals bandwidth from the first and
    # destabilises live view and the AI together.
    record_enabled: bool = True
    record_dir: str = "data/recordings"
    # Segment length. MediaMTX can only cut on a KEYFRAME, so a segment runs
    # from this target to the next one — real length is >= this and under
    # (this + one GOP). 15 s (owner, 2026-12-09; was 5 s): a third of the files
    # and of the playlist lines and piece requests; the newest footage becomes
    # playable ~15 s after it happened (was ~5 s) and a fall clip goes out
    # ~10 s later.
    record_segment_secs: int = 15
    # Rolling retention: keep only the last N hours of person-clips. Because we
    # record ONLY on person detection, self-expiring each segment N hours after
    # it was written yields exactly a rolling N-hour window of "who was in frame"
    # per camera — a camera that saw nobody stores nothing. MediaMTX does the
    # deletion (recordDeleteAfter).
    record_retention_hours: int = 12
    # Keep recording this long after the last person leaves frame: it bridges
    # detection dropouts and a quick reappearance, so one visit stays ONE
    # clip. Any absence shorter than this never becomes a gap. 30 s: at 10 s a
    # normal visit split into several sessions (bench, 2026-09-23: 137 of 236
    # restarted within 30 s of stopping), each a cloud start/stop event.
    record_post_roll_secs: float = 30.0
    record_poll_secs: float = 0.5          # detection-buffer poll cadence
    # ---- Recording trigger precision (kills night false-positive clips) ------
    # A person box must occupy at least this fraction of the frame AREA to start
    # a recording. Area (not height) so a FALLEN, horizontal person still passes
    # — it is orientation-free. Rules out a person on a distant TV/monitor, a
    # framed photo, or a tiny reflection, none of which are the room's subject.
    record_min_person_area_frac: float = 0.010     # ~1% of the frame
    # Flicker guard: a phantom (a chair the IR gain lifts over the bar for a
    # moment) appears in a poll or two and vanishes; a real person is seen
    # steadily. Require a qualifying person in >= confirm of the last `window`
    # detection polls before OPENING a recording. Stopping still uses post-roll,
    # so this only gates the START and never chops an active clip. At
    # record_poll_secs=0.5 the default asks for ~1.5s of steady presence.
    record_start_confirm_polls: int = 3
    record_start_window_polls: int = 4
    # When a clip OPENS, save one still with the detected person box(es) + their
    # confidence drawn on it, under data/recordings_proof/<device>/<date>/. A
    # glance-able audit of what triggered a recording (an empty office with a
    # green box on a white chair says "false positive" instantly). Self-expires
    # on the recording retention window. Off = no proof stills are written.
    record_proof_frames: bool = True
    # A zone the installer marked "Ignore" (a TV, a monitor wall, a framed
    # photo, a mirror — common/zone_roles.py) drops a person box (no tracking,
    # falls, no-motion or recording) only when at least ignore_zone_min_inside
    # of the BOX's area lies inside it: a reflection or a figure on a screen is
    # drawn whole inside the zone. A real person standing in front of it, in
    # the room, is nearer the camera — larger than the zone, or reaching below
    # it with their feet on the floor in front of the wall — and is kept.
    # 1.0 (owner, 2026-11-30; 0.95 before): only a box WHOLLY inside is
    # dropped — never a real person who merely overlaps the zone's picture area.
    ignore_zone_min_inside: float = 1.0
    # Names with these words (whole words) SUGGEST "Ignore" on the zones page,
    # and decide it for a zone saved before the choice existed.
    ignore_zone_keywords: str = "ignore,exclude,tv,television,screen,monitor,photo,poster,mirror"
    # Recordings carry AAC AUDIO (video + AAC = the one MP4 combo every player
    # and browser accepts). The cameras speak G.711/PCM, which MP4 can only
    # hold as the 2023 'ipcm' box many players reject — so a tiny per-camera
    # FFmpeg (supervised by MediaMTX via runOnInit) republishes the main
    # stream with the VIDEO COPIED untouched and only the ~8 kHz mono audio
    # re-encoded to AAC (~32 kbps — negligible CPU and disk). Live view is
    # untouched: WebRTC speaks G.711 natively, which is why live audio always
    # worked. False = video-only clips (also the automatic fallback when
    # ffmpeg is missing on the device).
    record_audio: bool = True
    ffmpeg_binary: str = "ffmpeg"           # audio-only transcode for recordings

    # ---- Fall incident clip -----------------------------------------
    # On a FALL alert, a clip of the already-recorded segments that hold 15 s
    # before and 15 s after the incident — whole, never cut (owner 2026-12-14:
    # 2-3 pieces of 15 s, about 30-45 s) — is joined as soon as the footage 15 s
    # after it is on disk (about 16 s after the fall), and sent to the cloud by its own call, saveSnapshotVideo, with the
    # SAME alertId and annotation as the still (which went at once by
    # saveSnapshot) — so the reviewer gets the moving footage alongside the
    # frame, linked by alertId. No re-encode (the stored
    # MPEG-TS is concatenated -c copy), so nothing runs on the Orin encoder.
    # Best-effort: if recording was OFF or no footage covers the instant the clip
    # is simply skipped (the alert + snapshot already went). Needs ffmpeg.
    fall_clip_enabled: bool = True
    fall_clip_pre_secs: float = 15.0        # footage kept BEFORE the fall instant
    fall_clip_post_secs: float = 15.0       # footage kept AFTER the fall instant
    fall_clip_cooldown_secs: float = 60.0   # one clip per camera per incident

    # ---- Talk-back (speaking through the camera speaker) --------------
    # A carer holds the mic button on the live wall and their voice comes out of
    # the camera in the room. It rides the camera's OWN local talk endpoint (see
    # talkback.protocol) — a separate short-lived socket that asks for the talk
    # session only, so the media backbone still pulls each camera exactly once
    # and nothing here touches ingestion, recording or live view.
    # Off by default: it is a speaker in someone's home, and it starts silent
    # until the device is deliberately commissioned for it.
    talkback_enabled: bool = False
    talkback_port: int = 8800              # TP-Link's local media port (not ONVIF's)
    talkback_timeout_secs: float = 8.0     # connect / handshake / write ceiling
    talkback_mode: str = "aec"             # camera-side echo cancellation ("half" also exists)
    # Three separate things, deliberately NOT tied together (talkback.lines,
    # talkback.sessions):
    #
    # 1. The CAMERA LINE — the edge's own talk session to each camera. Kept open
    #    by the edge, so a press never waits for the ~100-300 ms camera handshake.
    #    `always` keeps it open from boot; off = open only while a carer's page
    #    is connected (so the Tapo app can talk when nobody is watching).
    talkback_line_always: bool = True
    #    Optional keep-alive: one silent 20 ms frame after this many idle seconds,
    #    for firmware that closes a silent session. 0 = off; turn on only if
    #    /health shows the camera dropping idle lines.
    talkback_line_keepalive_secs: float = 0.0
    # 2. The FLOOR — who may speak into a camera right now. Taken on press, kept
    #    for this long after release so a carer can answer the resident without
    #    another carer cutting in, then free for anyone. There is NO limit on how
    #    long a carer speaks while holding the button.
    talkback_floor_hold_secs: float = 5.0
    # Outbound microphone gain, applied in the browser before G.711 encoding
    # with a soft limiter (see static/talk-worklet.js) so raising it cannot
    # clip into distortion. 1.0 = the microphone as captured. Raise it when a
    # camera is far from the person, but remember the camera's OWN speaker
    # volume lives in the Tapo app and is the bigger lever.
    talkback_mic_gain: float = 1.0

    # ---- ONVIF (WiFi camera discovery / PTZ) --------------------------
    onvif_discovery_secs: float = 4.0      # WS-Discovery multicast listen window
    # When multicast finds nothing (common on WiFi with AP/client isolation),
    # sweep the local /24 for ONVIF devices. Bounded + thread-pooled; safe to
    # leave on. A "deep" scan (?deep=1) always sweeps and widens the port list.
    onvif_unicast_fallback: bool = True
    # This device's fleet routing token, stored root-only and handed to the
    # service as the systemd credential
    # `edge_id` (config.account_config.effective_edge_id — read it there, never
    # here). Set EDGE_ID in jetson.env only to pin one on a bench with no fleet.
    # Two jobs:
    #   1) Live-link routing: it is the FIRST path segment of every public live
    #      link — https://<domain>/<edge_id>/<cam>/whep — and the key frp routes
    #      on (locations=["/<edge_id>"]). One shared domain + one shared port
    #      serve the whole fleet, disambiguated purely by this segment. Because it
    #      is effectively the access key to a house's cameras, make it long and
    #      unguessable, NOT "home_1234".
    #   2) PTZ/recording safety: the control endpoints OBEY ONLY commands whose
    #      edgeId matches this, so a misrouted command can't touch the wrong home.
    # Empty = single LAN device: no live-link prefix and no control check.
    edge_id: str = ""
    # Who may act on this device from the cloud — watch live, play back, move or
    # switch a camera, talk into a room (api/control_auth.authorize). The edge_id
    # above is an ADDRESS (it is in every live link), so each action also takes
    # an access token the app server signs for one carer, this device, one
    # action, for minutes. Live video takes one ALWAYS (owner, 2026-12-04); for
    # every other action: off = the edge_id alone, as before; optional = a
    # token, when sent, must be valid, a request without one still works (and is
    # counted: /system/health "access"); required = no token, no action (the
    # device's own signed-in console counts as signed in).
    access_tokens: Literal["off", "optional", "required"] = "optional"
    # Hard ceiling on a single PTZ move (ms). The edge always auto-stops after
    # this even if no stop/duration arrives, so a lost command can never leave a
    # motor spinning — which is why the cloud PTZ call has no stop action at all.
    # durationMs in the request is clamped to this.
    ptz_max_move_ms: int = 2000

    # ---- Hotspot (Jetson as WiFi AP for the household cameras) --------
    hotspot_interface: str = ""            # "" = auto-pick the first wifi device
    hotspot_connection_name: str = "ceravis-hotspot"

    # ---- Detection (YOLO26m) ----------------------------------------
    # Detection must scan the full frame, so it's the heaviest stage. 10 fps
    # is ample to catch new people; ByteTrack carries IDs between detections.
    # For 3-4 cameras dial this to 6-8 to keep GPU headroom.
    detection_weights: str = "yolo26m.pt"     # ultralytics auto-downloads
    detection_model_path: str = "models/detection/yolo26m.engine"
    # A person must clear THIS to be a detection at all. Raised from 0.35: at
    # night the IR/grayscale frame is out-of-distribution for YOLO, so furniture
    # (a light high-back chair reads as a seated silhouette), reflections and
    # sensor noise cross a low bar and spawn phantom "people". 0.45 is still
    # permissive for a real, clearly-visible person while cutting the weakest
    # phantoms across the WHOLE chain (recording, tracking, pose, rules).
    detection_confidence_threshold: float = 0.45
    # ...and the bar while the camera is on INFRARED (config/scene_rules.py,
    # the NIGHT rule set; NIGHT_DETECTION_CONFIDENCE_THRESHOLD). The detector
    # is less sure of a person in infrared (11-29 office: median box
    # confidence 0.81 at night, 0.88 by day). The same as by day until the
    # owner's labelled night footage settles another value.
    night_detection_confidence_threshold: float = 0.45
    detection_input_size: int = 640
    # How the frame is shrunk to the model's input (common/letterbox.py):
    # "linear" (the Ultralytics default) or "area" (averages the pixels a 4K
    # frame loses). Enlarging is always linear. To be settled by the measured
    # grid on the replay bench (plan 1G-b).
    letterbox_interpolation: str = "linear"
    # Per camera. A camera runs at detection_fps while a person is in view (or
    # was within detection_active_hold_secs) and at detection_idle_fps while its
    # room is empty — the way a smart camera spends its compute on activity, not
    # on an empty room. Anyone walking in is seen within 1/idle_fps and the
    # camera is back at full rate from that frame on, so falls, tracking and
    # recording see no difference. Measured 2026-09-23 (15W, AI off): detection
    # alone asked for 0.73 s of GPU per second at full rate on both cameras.
    detection_fps: float = 10.0
    # Cameras due at the same moment are detected in ONE GPU call, up to this
    # many frames. Needs an engine built with a dynamic batch (setup/
    # export_models.py builds new ones that way); an older one-frame engine is
    # simply used one frame at a time.
    detection_max_batch: int = 4
    detection_idle_fps: float = 2.0
    detection_active_hold_secs: float = 10.0

    # ---- Pose (YOLO26m-Pose) ---------------------------------------
    # Pose only runs when a person is present (idle-gated), on each person's
    # own padded CROP when the frame is big (pose/pose_runner.py): posed whole,
    # a 4K frame is shrunk 6 times and someone across the room is ~100 px tall
    # to the model.
    pose_weights: str = "yolo26m-pose.pt"     # ultralytics auto-downloads
    pose_model_path: str = "models/pose/yolo26m-pose.engine"
    pose_input_size: int = 640
    pose_confidence_threshold: float = 0.35
    # Pose inferences per second for one camera, shared by the people in view
    # (the one waiting longest first), and at most pose_person_fps for each —
    # the rate 1.1 posed its locked care recipient at. Pose is the largest GPU
    # user with the AI on.
    pose_fps: float = 12.0
    pose_person_fps: float = 6.0
    # Crops only when posing the whole frame would shrink it at least this many
    # times (a frame of 1920 px or more): a crop of a smaller frame only
    # enlarges pixels the camera never had (a 1280x720 frame is posed whole).
    pose_crop_min_scale: float = 3.0
    # The crop: the tracker's box padded by this fraction on every side (raised
    # arms, a foot mid-stride and a body tipping over all leave the box), then
    # letterboxed by the model.
    pose_crop_padding_frac: float = 0.25
    # A skeleton is a person's when its keypoint box fits their box by at least
    # this IoU, paired one to one with everyone it could belong to.
    pose_match_min_iou: float = 0.2

    # ---- Person moving (rules/person_motion_rule.py) ------------------
    # With TWO OR MORE people in view, one merged snapshot when people change
    # posture (standing, sitting, walking, lying), held for
    # posture_event_dwell_secs — a hand movement changes no posture and sends
    # nothing (owner, 2026-11-30). With one person, PostureRule narrates.
    person_motion_snapshots_enabled: bool = True
    # The first change opens a burst; changes on every camera in the next
    # this many seconds join it, so the home's movement is ONE alert.
    person_motion_gather_secs: float = 5.0
    # At most ONE person-moving alert per this many seconds OVERALL, all
    # cameras merged; changes in between are not saved up (the alert is about
    # the moment its photo shows). Also caps outbox load.
    # Override on a device with PERSON_MOTION_INTERVAL_SECS in jetson.env.
    person_motion_interval_secs: float = 60.0

    # ---- Tracking (clean-room BoT-SORT) -----------------------------
    # Two-stage ByteTrack association + Kalman, on box movement alone (nobody
    # is recognised in 2.0). A lost track is kept for tracker_lost_secs and
    # re-matched by position on return.
    tracker_high_thresh: float = 0.5
    tracker_low_thresh: float = 0.1
    tracker_new_track_thresh: float = 0.6
    # A box below tracker_new_track_thresh starts a track when it holds its
    # place: seen this many frames, over at least tracker_lost_secs (longer
    # than a lost track waits to be re-found, so a person missed for a moment
    # keeps their own track). A person first seen ALREADY lying (fell out of
    # view, the camera came back, the service restarted) scores 0.45-0.6 and
    # could otherwise never get a track — no pose, no FALLEN, no no-motion.
    # The rules count such a track as a person only once a skeleton is found
    # in it, so a chair or a coat that scores the same never is.
    tracker_persist_frames: int = 5
    # How long a LOST track (the person missed by the detector: turned, hidden
    # behind furniture or another person) survives to be re-found with its own
    # id. Seconds of wall time, not tracker updates: it was 10 updates, i.e. 1 s
    # at the active detection rate but 5 s at the idle rate, and frames with
    # nobody in them did not count at all — so a track could outlive an empty
    # room indefinitely and be inherited by the next person at that spot.
    tracker_lost_secs: float = 2.0
    tracker_match_thresh: float = 0.8
    # A person who goes down keeps their id (owner, 2026-12-14: in a quick
    # fall the person was lost and came back as a new one, read as standing).
    # tracker_continue_low: boxes under the camera's person bar, down to
    # tracker_low_thresh, may CONTINUE a person already tracked — a body
    # mid-fall or lying scores low — never start one (ByteTrack's low stage;
    # the bar used to throw them away first). tracker_down_reach: a box no
    # overlap could claim — a standing box became a lying one — is that
    # person when it lies where they just stood and nobody else can own it
    # (BoTSORT._went_down).
    # tracker_down_lost_secs: a person lost while DOWN (their box well under
    # their standing height) is waited for this long at that spot, not
    # tracker_lost_secs: lying low, they often show no box at all for
    # seconds (11-29 F2: 3.5 s) and must come back as themselves.
    tracker_continue_low: bool = True
    tracker_down_reach: bool = True
    tracker_down_lost_secs: float = 6.0

    # ---- Night vision (ingestion/illumination.py) -------------------
    # When a room goes dark the camera streams INFRARED: monochrome, and its
    # brightness is IR reflectance, not visible colour. Detection, pose and
    # motion are shape-driven and barely notice. Identity does — a colour-trained
    # appearance model cannot vouch for a person it only knows in colour. So the
    # modality of every camera is tracked (ONE owner) and each camera runs the
    # night rule set while it is on infrared (below). A camera in colour runs
    # EXACTLY the day rule set.
    #
    # Master switch. False = every camera reads as colour, i.e. the behaviour
    # before night vision existed.
    illumination_enabled: bool = True
    illumination_poll_secs: float = 1.0          # one 160-px frame measurement / camera
    # Colour VARIATION (90th percentile of per-pixel chroma distance from the
    # frame's own median chroma; a uniform tint scores ~0). IR frames measure
    # ~0-2, lit colour rooms well above 6. Between the two is a dead band where
    # the image alone is not decisive: the current mode holds, or a camera that
    # reports its IR-cut filter over ONVIF settles it. /system/status shows the
    # live value per camera, which is how these are tuned on site.
    illumination_ir_max_chroma: float = 3.0
    illumination_color_min_chroma: float = 6.0
    # Agreeing decisive samples in a row before a camera switches (~3 s) — a
    # passing headlight or a flicking lamp cannot flap it.
    illumination_confirm_samples: int = 3
    # Ask each ONVIF camera for its IrCutFilter position (read-only). A camera
    # that does not report it (Tapo) is asked again only every recheck_secs.
    illumination_onvif: bool = True
    illumination_onvif_poll_secs: float = 300.0
    illumination_onvif_recheck_secs: float = 3600.0

    # ---- Posture (sitting / standing / walking / fallen) ------------
    # Walking is scale-normalized (motion relative to the person's own body
    # size) and temporally confirmed, so a chair-swivel near the camera is no
    # longer mistaken for walking. The legacy pixel threshold is retained for
    # back-compat but no longer drives the decision.
    walking_motion_window_secs: float = 1.5
    walking_motion_body_fraction: float = 0.6       # body-lengths / sec to qualify
    walking_confirm_frames: int = 3                 # consecutive frames before WALKING
    walking_min_pixels: float = 12.0                # absolute displacement floor
    # Sit<->stand transitions must be corroborated by head vertical motion
    # (head rises to stand, falls to sit) — stops a small seated shift, or the
    # legs leaving the frame, from flipping the label. View-invariant.
    posture_transition_head_frac: float = 0.15      # head move (× body length) to corroborate
    posture_transition_confirm_frames: int = 3      # frames of corroboration to switch
    # Legs missing has TWO very different meanings, and the classifier must not
    # confuse them (all body-relative — no camera calibration needed):
    #   CUT OFF by the frame edge (walking out) -> HOLD, never read as sitting;
    #   HIDDEN by furniture (a table/desk)       -> read sit<->stand from the HEAD.
    # Truncation: the lowest confident keypoint sitting within this fraction of
    # the frame bottom means the legs below are clipped, so their geometry is
    # unreliable and any sit/stand read from them is suppressed.
    posture_truncation_margin_frac: float = 0.05
    # When the legs are HIDDEN (not clipped), a head drop/rise of this many body-
    # lengths over the motion window is a sit/stand — the cue that still works
    # behind a desk. Larger than the corroboration frac above because here it is
    # the ONLY evidence (no knee angle to back it up).
    posture_occluded_sit_head_frac: float = 0.20
    # ...and the HIPS must move the same way by at least this (torso lengths):
    # standing up / sitting down moves the hips ~one torso length; a seated
    # person lifting the head off a desk moved the head 0.40 up with the hips
    # 0.23 DOWN (bench, 2026-09-29) and was read as standing up.
    posture_occluded_hip_frac: float = 0.20
    # Receding guard: a person walking AWAY shrinks uniformly and their head also
    # slides down the image — which is NOT a sit. Treat a body-scale change beyond
    # this fraction over the window as approach/recede and veto a head-only
    # sit/stand call.
    posture_recede_shrink_frac: float = 0.15
    # A hard camera angle (ceiling mount, heavy foreshortening) makes the knee
    # geometry noisy. Require the FIRST sit/stand commit to agree for this many
    # frames so one bad frame cannot stamp a wrong posture that then has to be
    # corroborated away.
    posture_commit_frames: int = 2
    # Seated facing the camera, the thigh points at the lens: its image length
    # shrinks against the shin and the 2D knee angle reads nearly straight, so
    # sofa sitters near the camera were classed STANDING (bench, 2026-09-29:
    # 16 of 19 at knee 149-170 deg). thigh/shin below this with a knee below
    # posture_sit_max_knee_deg = SITTING. Measured near the camera: sitters
    # 0.57-0.82, standing/walking 1.02-1.70; of 45 people the rule flips, 1 real
    # person was standing (and 8 were reflections in a glass door).
    posture_sit_thigh_shin_max: float = 0.85
    posture_sit_max_knee_deg: float = 172.0
    # Legs HIDDEN by furniture and no posture yet: upright (torso below this
    # angle) with the hips staying within posture_hidden_sit_max_move torso-
    # lengths for posture_hidden_sit_secs = SITTING (soft: replaced by the legs'
    # own evidence when they show). Bench, 2026-09-29: 13 of 14 people seated at
    # desks (knees / ankles hidden, hips visible) stayed UNKNOWN for a minute.
    posture_hidden_sit_secs: float = 5.0
    # Sitting read from the person's OWN upright height (posture_classifier
    # _own_sit, plan 1C-a): the head this many torso lengths and the hips this
    # many below where they last stood still and upright (within
    # posture_own_ref_secs), at the same spot, held posture_own_sit_secs.
    # Measured 2026-11-29 (office): sits facing the camera 0.6 / 0.2, side-on
    # 1.1 / 1.1; standing still, walking and stooping stay below.
    posture_own_sit_head_drop: float = 0.5
    posture_own_sit_hip_drop: float = 0.1
    posture_own_sit_secs: float = 0.5
    # ...and up again: the head back within this many torso lengths of the
    # height they stood at, the hips above the seat (posture_own_sit_hip_drop).
    posture_own_stand_head_frac: float = 0.3
    posture_own_ref_secs: float = 5.0
    posture_hidden_sit_max_move: float = 0.3
    posture_hidden_sit_max_torso_deg: float = 45.0
    # ...and with the legs hidden, HIPS travelling at least this many torso
    # lengths over the motion window — half of it in EACH half of the window —
    # = walking = STANDING (soft). Walking covers ~3 torso lengths in 1.5 s;
    # arms and head moving at a desk move the keypoint centroid but not the
    # hips (a seated worker typing read as a mover on the centroid), and one
    # bad hip reading at a track's birth is a jump in one half only.
    posture_hidden_walk_travel: float = 1.0
    # ...and every posture change (first commit, sit<->stand, walking) must
    # ALSO have held this long: a short time window instead of a bare frame
    # count, which meant 0.25 s at 12 poses/s but 0.7 s at 4.5 (the pose rate
    # varies with load and with the number of people in view).
    posture_confirm_secs: float = 0.4
    # A posture CHANGE is only announced (standing_up, sitting_down, walking_
    # started/stopped — each a cloud snapshot) once the new posture has held
    # this long. The classifier's own confirmations above count FRAMES, i.e. a
    # fraction of a second at pose rate, so someone pausing between steps
    # flipped WALKING<->STANDING every second (2026-09-23: 77 walking events,
    # 1-2 s apart). Seconds, not frames, so it means the same at any POSE_FPS.
    # Narration only — falls, stillness and location read the live posture.
    posture_event_dwell_secs: float = 3.0
    # The one person lost from view this long (sitting down behind a desk, a
    # new track when found again) keeps their posture history, so the sit they
    # were in the middle of is still announced (rules/posture_rule.py).
    posture_event_gap_secs: float = 10.0
    fall_torso_angle_deg: float = 60.0              # > = horizontal
    fall_confirmation_frames: int = 3
    # ...lasting at least this long (a few hundred ms of horizontal torso, not a
    # single frame or a burst of them) — together with the hip drop below.
    fall_confirm_secs: float = 0.4
    fall_cooldown_secs: float = 30.0
    # A frame with no torso (hips or shoulders hidden by a duvet, a bed edge, a
    # carer) or a torso in the jitter band just under fall_torso_angle_deg
    # (within this many degrees) is no evidence either way: it HOLDS a fall
    # streak instead of ending it. One 10 px hip jitter on a 40 px torso moves
    # the angle 7-14 deg, and a single such frame used to restart the streak.
    fall_angle_hysteresis_deg: float = 15.0
    # ...for at most this long since the streak's last horizontal frame. A
    # confirmed fall stays FALLEN until the person is seen upright.
    fall_hold_secs: float = 2.0
    # ---- Fall: detection IS the alert (prioritised, no wait) ---------
    # A confirmed FALLEN label (fall_confirmation_frames of ~horizontal torso)
    # whose head is at/near the ground raises the fall alert the instant it is
    # seen — no post-fall immobility wait, because a person who fell is a fall
    # to report whether or not they then lie still. The near-floor test is the
    # one discriminator that separates a fall (head drops to the floor) from
    # bending over (torso horizontal, head still high).
    # Floor reference: a zone named with this word (whole word) marks the ground
    # plane. A standing/bending person's head sits ABOVE (outside) it; a fallen
    # person's head drops INTO it — view-tolerant, no calibration.
    floor_zone_keyword: str = "floor"
    # With NO floor zone drawn we can't test "near the floor", so a confirmed
    # horizontal is taken as a fall (fail loud). Set True to instead require a
    # floor zone match before alerting (fewer false positives, but misses falls
    # outside the drawn zone) — draw a floor zone and this stays a good default.
    fall_require_near_floor: bool = False
    # A fall carries the HIPS to the ground; bending over, or slumping forward
    # onto a desk, pivots about hips that stay where they were. So a horizontal
    # torso is a fall only when the hips also dropped this many torso-lengths
    # below their highest point in the last fall_descent_window_secs. Measured
    # on the bench (2026-09-24, no zones drawn): all 42 pose-confirmed "falls"
    # in 5 h were people bending or leaning at a desk. A standing fall drops the
    # hips ~1.5 torso-lengths, a fall from a chair or out of bed ~0.8.
    # 0 = off (any confirmed horizontal torso is a fall).
    fall_min_hip_drop: float = 0.5
    fall_descent_window_secs: float = 4.0
    # Where the hips were before the fall: this quantile of the window's hip
    # heights (0 = the single highest read), so one hip read too high does not
    # make a stoop look like a drop.
    fall_hip_peak_quantile: float = 0.2
    # Three more ways into the same fall machine (owner, 2026-11-29: "safe
    # only" — sensitivity first). Each holds for its time AND at least
    # fall_confirmation_frames skeletons, then raises the same FALLEN label
    # and the same one alert:
    # (b) the HEAD BELOW THE HIPS — bending to the floor, kneeling head down,
    #     crawling — for fall_head_low_secs, once the person was seen upright
    #     (head at least fall_upright_head_frac torso lengths above the hips)
    #     within fall_upright_recent_secs: someone found lying in bed with the
    #     head lower than the hips in the picture is no new fall.
    fall_head_low_secs: float = 2.0
    fall_upright_head_frac: float = 0.5
    fall_upright_recent_secs: float = 10.0
    # (c) the HIPS AT FLOOR HEIGHT — at least fall_floor_drop torso lengths
    #     below the person's own standing hip height at that spot, taken within
    #     fall_floor_ref_secs — for fall_floor_secs without travelling: a slow
    #     collapse, a slide down a wall or off a chair, a fall straight toward
    #     or away from the camera, and sitting on the floor (it looks the
    #     same). A chair or sofa seat is well under it (tonight: 0.2-0.7).
    fall_floor_drop: float = 1.3
    fall_floor_secs: float = 1.0
    fall_floor_ref_secs: float = 15.0
    # (d) a SEATED SLUMP — seated, the torso tipped fall_torso_angle_deg or
    #     more (head down onto a desk or a table, or sideways in a chair) for
    #     fall_slump_secs: fainting or dozing off where nobody lies down. In a
    #     rest place (bed, sofa, recliner) at furniture height it is "lying
    #     down".
    fall_slump_secs: float = 5.0
    # (e) lying: the spine at least fall_torso_angle_deg from vertical and the
    # legs level with the body — the lowest knee / ankle seen at most this many
    # torso lengths below the hips (sitting, a slump or a stoop: 2-3) — for
    # fall_lying_secs. Swept on the 11-29 office session (owner, 2026-11-30):
    # all five sofa lie-downs, no false fire in 43 min, day and night. In a rest
    # zone at bed height it is "lying down"; elsewhere a fall.
    fall_lying_legs_drop: float = 0.8
    # ...and no shin hanging: an ankle at most this far below its knee (seated,
    # even slumped onto a desk, the shin hangs ~0.7-1 torso length).
    fall_lying_shin_drop: float = 0.5
    fall_lying_secs: float = 1.0
    # ...and a fall the detector loses sight of — face-down on the floor or
    # lying behind a chair often has no box at all until the person gets up
    # (bench 2026-11-29: three falls, 2-5 s gaps). V1: a track lost for
    # fall_vanish_secs in the middle of the picture within
    # fall_vanish_down_secs of its head going below its hips. V2: a new track
    # already down at birth (tipped, head no more than
    # fall_vanish_reborn_head_frac torso lengths above the hips) where another
    # was lost fall_vanish_lost_secs to fall_vanish_reborn_secs before.
    fall_vanish_secs: float = 1.5
    fall_vanish_down_secs: float = 1.0
    fall_vanish_lost_secs: float = 1.0
    fall_vanish_reborn_secs: float = 5.0
    fall_vanish_reborn_head_frac: float = 0.25
    # Furniture zones give a height reference: a fall also counts when the body
    # drops BELOW the height of nearby furniture (table/chair/bed/counter) — the
    # "whole body lower than a table/chair/bed" rule. Draw these as named zones
    # (whole words, common/zone_roles.py).
    furniture_zone_keywords: str = ("bed,couch,sofa,recliner,chair,bench,lounge,"
                                    "table,counter,desk,dresser,stove")

    # ---- Storage ---------------------------------------------------
    # DATA_DIR when set (the service unit sets it), else the layout file's
    # (layout_value), else edge/data.
    data_dir: str = Field(default_factory=lambda: layout_value("CERAVIS_DATA_DIR", "data"))
    sqlite_path: str = "data/ceravis.db"

    # ---- Events / alerts -------------------------------------------
    # Event snapshots are saved S3-mirrored: <events_dir>/<device_id>/<date>/
    # <event_id>.jpg, so the cutover to the CERAVIS Health S3 bucket is a path
    # swap.
    events_dir: str = "data/events"
    event_snapshot_quality: int = 80
    # Longest side of an event snapshot, in pixels. These stills go to the cloud
    # for a carer's phone; the native-resolution footage stays on the device in
    # the recordings. Measured on the bench (2026-09-23): a 4K still is ~898 KB
    # and 84 ms to encode, 1920 px ~318 KB and 26 ms — and the 502/503 storm
    # that delayed a fall alert came from a burst of full-4K uploads.
    event_snapshot_max_px: int = 1920
    # Rolling retention for the device's own record of what happened: the rows
    # in the `events` table AND the snapshot JPEGs they point at, both expired
    # once they are older than this many days (0 = keep forever).
    #
    # Snapshots were the last unbounded writer on the data volume. Recordings
    # self-expire after RECORD_RETENTION_HOURS and the upload spool is capped by
    # OUTBOX_MAX_BLOB_MB, but a still is written for EVERY event — including the
    # once-a-minute welfare bursts, which alone can be ~300 frames a day — and
    # nothing ever deleted one. At ~200 KB a frame that is a few hundred MB a
    # month, growing until the disk the recordings live on is full.
    #
    # 14 days is far longer than anything reviews these locally (the cloud has
    # its own copy of every frame that mattered within seconds of the event) and
    # far longer than the 24h upload window, so an expiring snapshot is never
    # one a queued upload is still waiting on — and could not be anyway: the
    # outbox spools its own copy of the bytes. See EventStore.sweep_retention.
    event_retention_days: int = 14
    # A fall whose foot point is in a zone named with one of these words (whole
    # word; a zone also named with floor_zone_keyword never counts) is "lying
    # down" instead of a fall ONLY when the hips lie less than
    # rest_lying_max_drop torso lengths below the person's OWN standing hip
    # height — lying ON the bed or the sofa. Lower, or when that height is not
    # known, it is a fall: a fall out of bed onto the floor alerts. "chair",
    # "bench" and "lounge" are not rest places (a fall from a chair ends on the
    # floor; "Lounge floor" is a floor). Lying down is sent as a snapshot.
    rest_zone_keywords: str = "bed,couch,sofa,recliner"
    rest_lying_max_drop: float = 1.0
    # A fall alerted while the body, already horizontal, is still coming down
    # (hips at least fall_landing_drop torso lengths lower over the last
    # fall_landing_window_secs) has no resting height yet: it is a fall
    # wherever it is, never "lying down", and it cannot alert a second time as
    # "rolled out of bed" when it lands (a falling body drops ~2-4 torso
    # lengths a second; settling into bed is far slower).
    fall_landing_window_secs: float = 0.5
    fall_landing_drop: float = 0.25
    # Room-to-room moves (LocationRule): after a person leaves view, the room
    # they left stays a possible origin for this long — the walk through an
    # uncovered hallway between two cameras. Nobody is recognised, so the move
    # is read from timing: someone settling in another room within this gap
    # moved from there. Kept short (a walk between rooms, not a visit), so a
    # different person arriving much later is not taken for the one who left.
    room_transition_max_gap_secs: float = 120.0

    # ---- SYSTEM problems (rules/system_rule.py, plan 1E) --------------
    # A camera with no picture, a blank / covered picture, or an AI that stops
    # analysing raises ONE system_alert after this long, and one
    # system_restored when it is over — kept on the device only (the service
    # log, logs/system.jsonl), never sent to the app server (owner, 2026-12-14).
    system_alerts_enabled: bool = True
    system_blind_secs: float = 60.0

    # ---- CERAVIS application server (cloud) ------------------------
    # The Spring app that owns user accounts. Setup verifies the operator's email
    # against it before onboarding continues. Configure the server's address +
    # the API key. Leave base_url empty to run the device standalone.
    ceravis_api_base_url: str = "https://app.ceravishealth.in/ch"
    # The app-server API key: it signs only a device's very first sendOtp (every
    # call after is signed with the device's own key — integration/ceravis_api.py,
    # "Signed calls"); it never travels on a /v1/ai call. A SECRET: it comes only
    # from the root-only credential /etc/ceravis/credstore/ceravis_api_key
    # (setup/install_api_key.sh), never from this public repo. No default: a
    # device without the file has no key, and /system/status says so
    # (ceravis_api.api_key_problem, which also recognises the old revoked key).
    ceravis_api_key: str = ""
    # The fleet's camera login and TP-Link (Tapo) account password, and the
    # central FMS's live-token secret: SECRETS, from root-only credentials
    # (ceravis-secrets.env at install: CAMERA_USERNAME, CAMERA_PASSWORD,
    # TAPO_PASSWORD, FMS_HMAC_SECRET), never from jetson.env. Set, a camera the
    # scan finds connects with the camera login by itself (api/discovery_routes),
    # talk-back uses the Tapo password (talkback.credentials), and a live token
    # sealed with the FMS secret is taken (api/control_auth). Empty: as before.
    camera_username: str = ""
    camera_password: str = ""
    tapo_password: str = ""
    fms_hmac_secret: str = ""
    # Replies to the data calls (saveCamera … saveSnapshot) must carry the app
    # server's signature. OFF until the app server signs them (2026-11-20 it
    # signs only sendOtp / verifyOtp / userDetails / unassignDevice): until then
    # a data reply WITHOUT a signature is used (logged once per call), and one
    # whose signature does not match is always refused. Sign-in calls are
    # always checked.
    ceravis_api_require_signed_replies: bool = False
    # STOP-GAP (2026-11-28), off by default: the data calls (saveCamera …
    # saveSnapshot) carry the API key in "X-API-Key", UNSIGNED, as release 1.4.0
    # did, and need no device key. For a device the app server strands: after a
    # re-sign-in it refuses the very key it confirmed ("Invalid signature" on
    # every signed call), while it still takes the API key on data calls. The
    # sign-in calls (sendOtp, verifyOtp, userDetails, unassignDevice) stay
    # signed. A data reply cannot be checked then, so it is used only while
    # ceravis_api_require_signed_replies is off. Turn it off once the app
    # server keeps a renewed key: every call is signed again.
    ceravis_api_data_calls_api_key: bool = False
    # READ timeout (connect stays ~3 s, so an unreachable server still fails
    # fast). 20 s, not 8: the app server took 7-8 s to create an alert on
    # 2026-09-23, so an 8 s read abandoned a FALL alert the server was still
    # committing — a retry, an 18 s delay and a possible duplicate.
    ceravis_api_timeout_secs: float = 20.0
    # The READ timeout of a fall clip's upload (saveSnapshotVideo, 5-8 MB). 45 s
    # (owner, 2026-12-14): on the bench the app server answered a clip in
    # 13.5 s, and a clip sent right after its still twice outlasted 20 s; each
    # timeout sends the whole clip again.
    ceravis_api_clip_timeout_secs: float = 45.0
    # Externally-reachable base for the live links sent to the app server. In the
    # fleet model this is the shared domain fronted by the cloud Caddy, e.g.
    # https://edge.ceravishealth.in — TLS and the /<edge_id> path routing are
    # terminated upstream, so the link is <base>/<edge_id>/<cam>/whep with NO
    # port. Blank = LAN-direct: auto-derive from the host the browser used and hit
    # MediaMTX's WebRTC port on the device. Fleet mode requires edge_id set too.
    device_stream_base: str = ""
    # ALERT + snapshot event types, for everyone. Falls + the CRITICAL
    # no-motion welfare alert.
    cloud_alert_event_types: str = "fall,no_motion"
    cloud_alert_severities: str = "critical,warning"   # fallback if event_types is blank
    # Snapshot-ONLY event types (no saveAlert): posture transitions, the two
    # long-dwell bursts (no_motion_snapshot / no_transition_snapshot), and the
    # zone/room moves (area_transition / room_transition), and person-moving.
    cloud_snapshot_event_types: str = (
        "standing_up,sitting_down,walking_started,walking_stopped,"
        "no_motion_snapshot,no_transition_snapshot,"
        "area_transition,room_transition,"
        "person_motion_snapshot,lying_down")

    # ---- Device status heartbeat (edge -> app server presence) ------
    # A tiny periodic POST telling the app server this device is ALIVE and which
    # of its cameras are actually ingesting into MediaMTX right now. Two truths
    # it carries that nothing else does:
    #   1) PRESENCE. The edge can only ever report itself ON — it must be running
    #      to send at all. A powered-off or internet-cut device is detected by
    #      the ABSENCE of these beats, never by a message from it, so the app
    #      server must mark a device OFFLINE after it misses ~3 in a row.
    #   2) PER-CAMERA on/off, measured at the MediaMTX ingestion point (path
    #      ready = the camera's video is really reaching the whole application),
    #      which is the truthful signal: a camera can be pingable yet not
    #      streaming, and this reports the state that actually feeds the system.
    # Purely additive and best-effort — a failure here never touches cameras, AI
    # or recording. Identified by edgeId (the app server can map edgeId ->
    # account on its own; the device sends no user id). Carries the API key in X-API-Key (the
    # /v1/ai calls are signed instead). Blank url = feature OFF (device standalone).
    #
    # TURNED OFF (2026-08-27, by request): blank = the reporter thread never
    # starts, so the device sends no beat at all. Two consequences to know about
    # while it is off — (1) the cloud can no longer tell this device is alive,
    # because absence of beats WAS the liveness signal; (2) one fewer "server
    # is reachable" signal for the cloud outbox — any other answered call (a
    # recordingEvent, an upload) still sends what it kept, and its own capped
    # backoff (outbox_backoff_max_secs) is the floor.
    # To switch it back on, restore the url below:
    #   https://app.ceravishealth.in/ch/v1/ai/edge/status
    status_heartbeat_url: str = ""
    status_heartbeat_interval_secs: float = 60.0

    # ---- Scheduled reboot + reboot authorisation --------------------
    # A nightly restart clears whatever a 24h run accumulated — leaked handles,
    # fragmented memory, a wedged driver — at the hour a care home is quietest.
    # systemd owns the SCHEDULE (infra/systemd/ceravis-reboot.timer); these
    # values describe it for the status surface and drive the installer, so the
    # timer and the API never disagree about when it runs.
    reboot_scheduled_enabled: bool = True
    reboot_window_start_hour: int = 3        # 03:00 local, randomised over 1h
    # A scheduled reboot is refused in the first minutes after a boot. On RTC-less
    # hardware a clock step can make the wall-clock timer fire right after boot;
    # this is the final backstop that stops that ever becoming a boot→reboot loop.
    reboot_min_uptime_secs: float = 600.0    # 10 min
    # How strong tonight's maintenance is. A FULL reboot only once the device
    # has been up this long (weekly); every other night a light REFRESH instead
    # (maintenance/refresh.py): the cameras restarted one at a time, then the
    # edge service restarted cleanly — fresh connections, buffers, GPU contexts
    # and heap, without taking the whole device down every night. Same window,
    # same safety gates.
    reboot_interval_days: float = 7.0
    refresh_cameras: bool = True
    refresh_camera_ready_timeout_secs: float = 150.0
    # A reboot must not strand an undelivered fall. The outbox is durable so
    # nothing is LOST, but delivery is delayed by the boot time — which is
    # exactly the delay an alert cannot afford. The scheduled run defers to
    # tomorrow; a human can still override deliberately.
    reboot_defer_on_pending_alerts: bool = True
    # Manual reboot is password-gated: the edge_id that authenticates every
    # other control endpoint travels in the URL of every fleet request, so it
    # is not a secret. Attempts are rate-limited so the PBKDF2 hash cannot be
    # ground down online.
    reboot_max_attempts: int = 5
    reboot_lockout_secs: float = 300.0
    # Long enough for the HTTP response and the log line to flush before the
    # kernel goes down — a reboot nobody was told about looks like a crash.
    reboot_delay_secs: float = 3.0
    reboot_command: str = "sudo -n /bin/systemctl reboot"

    # ---- Cloud outbox (the uploads whose send failed) ----------------
    # Every event-path upload (saveAlert + its saveSnapshot stills and
    # saveSnapshotVideo fall clips) is SENT LIVE the moment it is raised, side
    # by side. Only a failed send is kept in SQLite on the SSD, and kept uploads
    # go FALLS FIRST, then oldest first, as soon as any app-server call is
    # answered again (a recordingEvent, an upload, the status beat) — so a
    # network outage delays delivery instead of losing the incident. A kept job's media is deleted only
    # when its call SUCCEEDS, and a delivering device holds no spool at all.
    #
    # NOTHING IS DROPPED FOR AN ERROR. Every failure — a dead link, a 5xx, a 4xx
    # (including a server mid-maintenance returning 400), even 401/404 — just
    # schedules another attempt. The ONLY thing that ever gives up on a job is
    # the outer age window below: a job undelivered for this long is dropped, the
    # single safety bound so a server that never returns cannot fill the disk
    # forever. 48h covers a long weekend of downtime.
    outbox_window_secs: float = 172800.0     # 48h: the ONLY thing that drops a job
    # Disk-safety caps — the last-resort valve if the volume genuinely fills
    # during a long outage. Eviction is lowest-priority-oldest first, so only
    # AMBIENT wallpaper is shed; a fall or alert is never the victim. Sized for
    # ~48h of normal traffic so they do not bite in ordinary operation.
    outbox_max_items: int = 5000             # pending jobs
    outbox_max_blob_mb: float = 1024.0       # media the queue spooled itself (clips)
    # Retry backoff (exponential, jittered) between attempts on a failing job.
    # The cap is also the slowest probe of a server that stays down (one kept
    # upload per pause). A failing job backs off here while the sender steps
    # around it to deliver others — it never blocks the queue.
    outbox_backoff_base_secs: float = 2.0
    outbox_backoff_max_secs: float = 30.0
    # An idle drainer sleeps until a failed upload or an answered call wakes it;
    # this is only the safety beat (it also paces the window trim).
    outbox_poll_secs: float = 30.0
    # How long a finished (sent or dropped) job stays as a receipt for the sync
    # console before the row is pruned.
    outbox_history_secs: float = 21600.0     # 6h
    # Load control toward the app server. After no answer or an overload answer
    # (429/502/503/504) sending of kept uploads pauses — doubling per consecutive
    # one, or as long as a Retry-After says — capped SHORT when an alarm failed
    # and longer otherwise; ambient photos raised meanwhile are kept instead of
    # sent (an alarm is always tried live). A kept ambient backlog is paced to
    # at most one per interval.
    outbox_overload_pause_max_secs: float = 60.0
    outbox_overload_pause_max_urgent_secs: float = 5.0
    outbox_bulk_min_interval_secs: float = 1.0
    # A REFUSED upload — the server read it and answered 4xx (400 "Invalid
    # Data", 401, 404, 422; not 408/429) — gets the same answer if the same
    # bytes are sent again 30 s later. Such a job backs off up to
    # outbox_rejected_backoff_max_secs, and while uploads are refused the kept
    # ones are probed ONE per pause (doubling up to outbox_rejected_pause_max_
    # secs), never back to back. Still never dropped for it (only the 48h
    # window drops); an alarm is still tried live; the first accepted call sends
    # everything kept at once. (Bench 2026-11-29: every upload refused with 400
    # — 141 kept uploads retried every 30 s, 3,705 calls an hour.)
    outbox_rejected_backoff_max_secs: float = 1800.0
    outbox_rejected_pause_max_secs: float = 600.0

    # ---- Long-dwell welfare checks (StillnessRule) ------------------
    # A 75-min slot: WINDOW minutes quiet, then one snapshot per minute for
    # (COUNT) minutes, then the slot resets and repeats.
    #   NO MOTION   = the whole pose skeleton is frozen (no keypoint moving) for
    #                 the window -> CRITICAL alert + a snapshot each minute (the
    #                 serious case: possible collapse / unconsciousness).
    #   NO TRANSITION = posture unchanged (still active/moving, e.g. seated and
    #                 knitting) for the window -> snapshot-only burst (suppressed
    #                 while no-motion is active).
    stillness_window_secs: float = 3600.0        # 60 min quiet before the burst
    stillness_burst_interval_secs: float = 60.0  # one snapshot per minute
    stillness_burst_count: int = 15              # for 15 minutes (-> 75-min slot)
    pose_move_frac: float = 0.15                 # keypoint drift (×torso length) = MOTION

    # ---- Person motion detector (rules/person_motion.py) -------------
    # Replaces the old max-over-keypoints statistic, which called 72.9% of ticks
    # "motion" on a genuinely motionless person and made no_motion unreachable.
    # POSE channel — gross body movement only. Pose cannot resolve a seated
    # person's hand movement (the wrist sits near 0.44 confidence with ~13 px of
    # jitter while the hand moves 18-34 px), so it is not asked to; the pixel
    # channel carries sensitivity.
    pose_still_window: int = 5               # frames in the robust median (both sides)
    pose_still_min_conf: float = 0.35        # below this a joint is ignored entirely
    pose_still_conf_weight: float = 2.0      # thr × (1 + k(1-conf)) — mirrors the noise
    pose_still_min_joints: int = 3           # joints that must move together
    pose_still_scale_bbox_frac: float = 0.25  # scale floor — torso foreshortens when seated
    # PIXEL channel — the primary, sensitive one. ROI is anchored in FRAME
    # coordinates and never follows the tracker box: 3 px of box jitter measures
    # 0.047, MORE than a real 25 px hand movement at 0.040.
    pixel_still_enabled: bool = True
    pixel_still_size: int = 32               # signature is size×size, area-downscaled
    pixel_still_pad_frac: float = 0.10       # ROI padding around the anchor bbox
    pixel_still_min_roi_px: int = 24         # below this the ROI is too small to judge
    # SELF-CALIBRATING trigger: max(pixel_move_thresh, p20(recent MAD) × ratio).
    # A fixed absolute MAD cannot suit every camera — real sensors carry H.264
    # blocking, auto-exposure micro-adjustments and mains flicker that a clean
    # synthetic model badly underestimates, which is exactly how the first
    # attempt shipped a threshold far below a real scene's noise floor and left
    # the channel asserting motion on every tick. pixel_move_thresh is now only
    # an absolute MINIMUM; the ratio does the real work.
    pixel_move_thresh: float = 0.0030        # absolute floor, deliberately low
    pixel_move_ratio: float = 3.0            # × the measured scene noise floor
    pixel_noise_window: int = 120            # samples in the noise estimate
    pixel_noise_min_samples: int = 20        # never fire before the scene is learnt
    # FUSION — M of the last N ticks, not M CONSECUTIVE. Real movement is
    # intermittent (hand moves, pauses, moves) and consecutive-tick hysteresis is
    # blind to exactly that, while a sliding window still cancels noise.
    motion_confirm_m: int = 2
    motion_confirm_n: int = 3

    # This device's name everywhere it is shown or filed (status pages, event and
    # proof folders): "ceravis-<code>", derived from the Jetson's own serial by
    # common/device_identity — unique per device and the same across re-flashes.
    # Set DEVICE_ID only to override it.
    device_id: str = ""

    # ---- Paths -------------------------------------------------------
    # Every file location resolves to ONE absolute path here, so nothing depends
    # on the folder the process was started from. A relative value is anchored:
    # "data/…" under data_dir, "models/…" under models_dir, anything else under
    # the edge/ app folder. data_dir and models_dir themselves are relative to
    # edge/ unless absolute — the production layout sets DATA_DIR=/var/lib/ceravis
    # and MODELS_DIR=<release>/models, in the systemd unit and the layout file.
    models_dir: str = Field(default_factory=lambda: layout_value("CERAVIS_MODELS_DIR", "models"))

    model_config = SettingsConfigDict(
        # Resolve relative to the repo, not the process cwd, so the env file
        # is found whether launched by systemd, a shell, or an IDE.
        #
        # ONE env file, tracked in git. Nothing at runtime writes to it, so it
        # stays a pure, hand-edited config that `git pull` never collides with.
        # A setting it names — even as an empty KEY= — wins over a credential
        # below, so a secret's own setting is never listed there.
        env_file=str(APP_DIR / "infra" / "env" / "jetson.env"),
        env_file_encoding="utf-8",
        # Secrets as systemd credentials (production): systemd copies each root-
        # only file from /etc/ceravis/credstore into a private folder only this
        # service can read and names it in $CREDENTIALS_DIRECTORY; a file there
        # named like a setting (ceravis_api_key) sets it. Never an environment
        # variable, so no child process (MediaMTX, ffmpeg) inherits it.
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
