from __future__ import annotations

import os
from functools import lru_cache
from pathlib import Path

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings
from pydantic_settings import SettingsConfigDict


# The edge/ app folder (this file is edge/config/settings.py).
APP_DIR = Path(__file__).resolve().parents[1]

# The settings that hold a file or folder location; _anchor makes each absolute.
_PATH_FIELDS = (
    "mediamtx_cert_dir", "record_dir", "sqlite_path", "events_dir",
    "detection_model_path", "pose_model_path", "reid_model_path", "reid_onnx_path",
    "face_detector_path", "face_recognizer_onnx_path", "face_recognizer_path",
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
    # press; 0 = never (the dev branch, so testing is not interrupted).
    ui_session_idle_minutes: int = 15
    # BENCH / TEST DEVICES ONLY. On: the /ui/ui-testing consoles (recordings.html,
    # monitor.html) work without the email sign-in, on the LAN and through the
    # fleet tunnel — the READ routes they need open (api/auth _TESTING), and the
    # camera list they read leaves every credential out. Every other screen and
    # every change still needs sign-in. Off by default; switched on per device
    # with a systemd drop-in (Environment=UI_TESTING_OPEN=true), never jetson.env.
    ui_testing_open: bool = False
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

    # ---- Ingestion (RTSP) -------------------------------------------
    # This is the AI's frame path and nothing else's — no viewer is ever served
    # from it (live video comes straight off MediaMTX over WebRTC), so every
    # setting here is tuned purely for getting the freshest possible frame to
    # YOLO. Capture rate is decoupled from inference: the frame buffer keeps only
    # the latest frame, so each consumer (detection/pose/reid) samples the
    # newest frame at ITS own rate. 0 = uncapped (drain at the camera's native
    # rate); any positive value is a ceiling on how often we decode.
    #
    # 15 fps: a deliberate ceiling, NOT a limitation. Nothing samples this buffer
    # faster than pose (12 fps); detection and tracking take 10, ReID 3, rules 1.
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
    # the browser/cloud (WebRTC + HLS over HTTPS), and the disk recorder
    # (person-triggered fMP4 segments). If the binary is missing the app falls
    # back to reading cameras directly (dev machines / degraded mode).
    mediamtx_binary: str = "/usr/local/bin/mediamtx"
    mediamtx_rtsp_port: int = 8554         # local restream the AI reads
    mediamtx_api_port: int = 9997          # control API (localhost only)
    mediamtx_hls_port: int = 8888          # HLS over HTTPS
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
    # (this + one GOP). 5s buys a finer scrub grain, a ~5s wait before the
    # newest clip is playable, and a tighter fall-clip cut, for 3x the files.
    record_segment_secs: int = 5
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
    # A recording is refused when the person's FOOT point falls inside a zone
    # whose name contains one of these words — the drawn "ignore" regions for a
    # TV, a monitor wall, a framed photo, a mirror, or a specific chair that will
    # not stop firing. Foot-point, so a real person standing IN FRONT of a
    # wall-mounted screen (feet on the floor, below it) is still recorded.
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
    # On a FALL alert, a short clip around the incident is merged from the
    # already-recorded segments (the one before + the one containing it + the one
    # after) and sent to the cloud via saveSnapshot with the SAME alertId and
    # annotation as the alert/still snapshot — so the reviewer gets the moving
    # footage alongside the frame, linked by alertId. No re-encode (the stored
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
    # This device's fleet routing token, issued by the FMS when the fleet agent
    # enrolls the device and handed to the service as the systemd credential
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
    # The fleet agent (a separate unit; jetson.env FLEET_AGENT_ENABLED, read by the
    # installers too). Off: it is not installed or run, and the setup checks do
    # not ask for it; the edge_id above stays as it was issued.
    fleet_agent_enabled: bool = True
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
    detection_input_size: int = 640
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
    # Pose only runs when a person is present (idle-gated), and once a target
    # is locked it runs on the target's CROP only (smaller, sharper, focused).
    pose_weights: str = "yolo26m-pose.pt"     # ultralytics auto-downloads
    pose_model_path: str = "models/pose/yolo26m-pose.engine"
    pose_input_size: int = 640
    pose_confidence_threshold: float = 0.35
    pose_fps: float = 12.0
    # Once the target is locked its pose is SAMPLED at this rate (every 2nd
    # frame at pose_fps): posture changes far slower than the frame rate, and
    # every posture / fall decision is made over a time window (below). Pose
    # was the largest GPU user with the AI on (2026-09-24: 0.49 s of GPU per s).
    pose_locked_fps: float = 6.0
    # The target's pose crop: padded by this fraction of the box on every side
    # (raised arms, a foot mid-stride and a body tipping over all leave the
    # tracker's box — the ReID crop's 0.08 cut them off), then letterboxed.
    pose_crop_padding_frac: float = 0.25
    # The target's skeleton is the one whose keypoint box fits the target's
    # box (IoU >= pose_target_min_iou); one that fits a neighbour's box within
    # pose_target_margin_iou as well is ambiguous and that frame is not read.
    pose_target_min_iou: float = 0.3
    pose_target_margin_iou: float = 0.1

    # ---- ReID (OSNet by default; FastReid supported) ----------------
    # OSNet x1_0 is light + accurate — ideal for the Orin Nano. Build its
    # ONNX and engine with setup/export_models.py. FastReid BoT_R50 works too: drop its
    # ONNX at reid_onnx_path and set reid_embedding_dim=2048.
    reid_model_name: str = "osnet_x1_0"      # torchreid model (setup/export_models.py)
    reid_model_path: str = "models/reid/reid.engine"
    reid_onnx_path: str = "models/reid/reid.onnx"
    reid_onnx_url: str = ""                   # optional: download a prebuilt ONNX
    reid_input_height: int = 256
    reid_input_width: int = 128
    reid_embedding_dim: int = 512            # osnet_x1_0 = 512; BoT_R50 = 2048
    reid_fps: float = 3.0
    # ---- Lock bars — the DAYLIGHT rule set (config/scene_rules.py) ------
    # Every identity threshold below is the DAY value; an infrared camera reads
    # its own night_* value where one is set (see "Night rule set" below).
    # The day bars are RESTORED (2026-09-25, the user's call) to the values from
    # before night vision existed: keep 0.55, new lock 0.60, learn 0.70, recency
    # 0.65 — the tracking the recipient was happy with. Measured trade-off with
    # the current body model (ImageNet OSNet, bench 2026-09-23, 836-853 stranger
    # crops vs the recipient's gallery), share of STRANGER crops that pass:
    #   keep    0.55: 78%     (0.70: 9.4%)
    #   acquire 0.60: 49.5%   (0.80: 0.6%)
    #   learn   0.70: 9.4%    (0.85: 0%)
    # i.e. with several people in view a stranger can be taken for the
    # recipient. The pick margin, the negative pool and the recency veto below
    # are the day guards against that; the lasting fix is a stronger identity
    # signal (face / a better body model), after which these are re-measured.
    reid_match_threshold: float = 0.55       # cosine; keep / verify a lock

    # ---- Hybrid set-to-set matching ---------------------------------
    # The query is scored against EVERY stored vector of each recipient and
    # aggregated, instead of trusting a single top-1 vector. A lock needs a
    # strong score AND a clear margin over the runner-up AND a majority of the
    # recipient's vectors agreeing — so a fleeting look-alike can't steal the ID.
    reid_hybrid_alpha: float = 0.6           # weight on best-single vs mean-top-k
    reid_hybrid_top_k: int = 5               # how many top vectors form the consensus
    reid_match_margin: float = 0.06          # best - runner-up recipient must exceed this
    reid_hybrid_min_votes: int = 1           # ≥N of the recipient's vectors above floor
    reid_hybrid_vote_floor: float = 0.45     # cosine floor for a vector to "vote"

    # ---- Adaptive ReID (online learning) ----------------------------
    # While the target is matched with HIGH confidence, novel body embeddings
    # are captured live (vectors only — no frames) into a per-recipient adaptive
    # store that also participates in matching. This absorbs appearance drift
    # (clothing/shawl changes). Enrolled embeddings are never overwritten.
    reid_adaptive_enabled: bool = True
    reid_adaptive_max: int = 100             # per recipient; over cap, the most
                                             # redundant vector is dropped (keeps
                                             # diverse outfits, not just newest)
    reid_adaptive_min_score: float = 0.70    # day: only capture above this match score
    reid_adaptive_dedup_cos: float = 0.92    # skip near-duplicates of existing vectors
    reid_adaptive_min_interval_secs: float = 4.0  # min seconds between capture attempts
    reid_adaptive_rebuild_secs: float = 5.0  # min seconds between gallery rebuilds

    # ---- Adaptive capture: SOLITUDE, not merely non-overlap ---------
    # Adaptive learning used to resume the moment boxes stopped overlapping.
    # Far too late: crop_person pads by crop_padding_frac, so a neighbour who
    # is merely STANDING NEAR already contributes pixels to the vector about
    # to be filed under the recipient's name. The drift is self-reinforcing —
    # a contaminated vector raises the neighbour's score, which makes them a
    # better capture candidate next time — and every number involved looks
    # healthy the whole way down.
    reid_adaptive_solitude_frac: float = 3.0   # no other centre within N box-widths

    # ---- Track memory (reid/track_memory.py) ------------------------
    # Body appearance for EVERY track, not just the target: a stranger's look
    # is what lets us tell them apart from the recipient later, and their exit
    # record turns a cross-room search from open-set into a handful of
    # candidates. Faces are deliberately not stored for non-targets.
    track_memory_per_track: int = 3          # embeddings kept per live track
    track_memory_max_exits: int = 64         # exit records retained
    track_memory_transit_secs: float = 45.0  # plausible room-to-room walk
    track_memory_min_score: float = 0.60     # weak continuation is no answer
    # Cross-camera re-find: when a re-find candidate also matches the recipient's
    # OWN recent exit looks from another room (their clothing seconds ago), blend
    # that in to lift the real recipient above a gallery look-alike. BOOST ONLY —
    # it never lowers the match bar, so precision is preserved.
    reid_continuation_weight: float = 0.35

    # ---- Auto-harvested negative pool -------------------------------
    # Solves the negative-gallery bootstrap: you cannot enrol household
    # members before you know who they are, and no family enrols every
    # visitor. Every confidently REJECTED track donates its look anonymously,
    # so the pool fills with exactly the people who really walk through this
    # house. Used only to REJECT, never to accept.
    reid_negative_pool_max: int = 200
    reid_negative_veto_score: float = 0.70   # looks like a known non-target

    # ---- Visitor motion snapshots (rules/visitor_rule.py) -----------
    # A snapshot of anyone who is NOT the recipient, while they are MOVING.
    # v1 fired on a fixed time cadence, so a visitor asleep on the sofa
    # produced the same burst as one walking around; motion is the trigger now.
    # A visitor is ANY fresh non-target track INCLUDING an unidentified one —
    # v1 required an identity record, which made the people it most needed to
    # capture invisible to it.
    visitor_snapshots_enabled: bool = True
    # Box-centre displacement as a fraction of box HEIGHT. Normalising by
    # height is what lets one threshold work at both ends of a room.
    visitor_motion_frac: float = 0.04
    # M-of-N, not N-consecutive: real movement is intermittent (someone pauses
    # mid-stride) while box jitter is independent tick to tick and cancels.
    visitor_motion_window: int = 5
    visitor_motion_hits: int = 2
    # At most ONE visitor snapshot per this many seconds PER CAMERA, however
    # many people are moving in that room (the least-recently-captured visitor
    # takes the slot). Per camera, not per track: a busy room or one tracker ID
    # switch would otherwise restart a per-track clock. Also caps outbox load.
    # Override on a device with VISITOR_SNAPSHOT_INTERVAL_SECS in jetson.env.
    visitor_snapshot_interval_secs: float = 60.0
    # While the recipient is being re-found across cameras (a transition), a
    # freshly-appeared unidentified person could be the recipient walking in.
    # Hold their FIRST visitor snapshot this long to let ReID claim them, so the
    # care recipient is never mislabelled a visitor during a handoff. Only
    # applies during an active search; ordinary visitors are unaffected.
    visitor_identity_grace_secs: float = 2.0

    # ---- Crop quality gate (reid/crop_quality.py) -------------------
    # Refuse to embed a crop that cannot support a decision. Most catastrophic
    # ReID errors are the network embedding garbage CONFIDENTLY — a blurred
    # smear or half a person returns a perfectly ordinary-looking vector, and
    # no score threshold can tell that its INPUT was meaningless. Gating before
    # the model also means a bad crop costs no GPU at all.
    crop_min_area_px: int = 3000        # ~55x55; below this it is upsampled noise
    crop_min_aspect: float = 1.2        # h/w — a person is taller than wide
    crop_max_aspect: float = 5.0        # beyond this it is not one standing person
    crop_edge_margin_frac: float = 0.01  # box within this of the edge = truncated
    crop_reject_truncated: bool = True   # half a torso must not become an identity
    crop_min_sharpness: float = 12.0     # Laplacian variance floor (motion blur)
    # Saturation points for the RANKING score (not gates): a crop at or above
    # these is 'as good as it needs to be' on that axis.
    crop_good_area_px: int = 30000
    crop_good_sharpness: float = 120.0

    # ---- Best-shot buffer (reid/best_shot.py) -----------------------
    # Identity questions arrive at awkward moments — mid-stride, mid-doorway.
    # Keeping the best few recent crops per track lets an identity event embed
    # the BEST look rather than the latest one, which costs nothing extra
    # because the crops already exist. Raising the frame rate instead would not
    # help: a blurred subject at 20 Hz is still blurred.
    best_shot_capacity: int = 4          # shots kept per track
    best_shot_max_age_secs: float = 6.0  # older shots are not evidence about now

    # ---- Appearance gating: proximity, not head-count ---------------
    # OSNet used to run every tick whenever 2+ people were in frame. But two
    # people at opposite ends of a room need no appearance to associate —
    # geometry is sufficient. Appearance is only load-bearing when a pair is
    # close enough to confuse, so gate on the closest pair instead.
    tracker_appearance_proximity_iou: float = 0.02   # any overlap at all
    tracker_appearance_proximity_frac: float = 1.5   # centres within N box-widths

    # ---- Event-triggered gallery matching ---------------------------
    # Identity does not need re-establishing every frame; it needs establishing
    # at TRANSITIONS and propagating otherwise. A recipient sitting still for an
    # hour cost ~10,800 matches at a flat 3 Hz. The heartbeat is the safety net
    # that re-checks a long-held lock occasionally.
    reid_event_driven: bool = True
    reid_heartbeat_secs: float = 20.0
    # A room counts as EMPTIED (lock dropped on that camera, exit filed, search
    # widened) only after nobody has been tracked there this long. Single
    # detection frames without the person — turning, motion blur, a moment
    # behind furniture — used to drop the lock on every miss. Short, so a real
    # departure is still handed to the next room at once.
    reid_empty_room_grace_secs: float = 1.5
    # ---- Recency memory (short-term "how they look RIGHT NOW") ------
    # The gallery is general (every outfit we ever stored) and therefore blunt at
    # reacquisition: two people can both clear a general threshold. This keeps the
    # target's last N confident, non-occluded embeddings so acquire/reacquire can
    # (a) BOOST the true target, who still looks exactly like they did seconds
    # ago, and (b) VETO a look-alike who squeaks over the gallery threshold but
    # matches nothing in the live recent window. Vectors only — no frames.
    reid_recency_enabled: bool = True
    reid_recency_max: int = 12               # embeddings kept per recipient
    reid_recency_ttl_secs: float = 120.0     # older looks stop counting as "recent"
    reid_recency_weight: float = 0.45        # blend: (1-w)*gallery + w*recency
    reid_recency_min_score: float = 0.45     # VETO floor — only when memory exists
    reid_recency_min_push_score: float = 0.65  # only remember confident sightings

    # ---- Pipeline focus / efficiency --------------------------------
    crop_padding_frac: float = 0.08          # margin around a person box for crops
    target_only_pose: bool = True            # once ReID locks the target, pose that crop only
    target_lock_ttl_secs: float = 5.0        # keep target lock this long after last sighting
    # Tracking (BoT-SORT + gated OSNet) runs on EVERY camera, always — the care
    # recipient must be followable the instant they step into any room, and the
    # visitor-snapshot stream is an INDEPENDENT mechanism that must see every
    # camera too. GPU is saved where it actually costs: pose is target-only
    # (target_only_pose), ReID VERIFIES only the locked track and never re-matches
    # the bystanders it already knows are not the recipient, and OSNet embedding is
    # proximity/rate-gated (see _maybe_embed). The old active-camera focus that ran
    # the whole chain on one camera is gone: it blinded the cross-camera handoff.

    # ---- Tracking (clean-room BoT-SORT) -----------------------------
    # Two-stage ByteTrack association + Kalman + OSNet appearance fusion. The
    # appearance term (the SAME OSNet that feeds the gallery) is what stops the
    # target ID jumping to a person who crosses in front; a lost track is kept
    # for tracker_lost_secs and re-matched by appearance on return.
    tracker_high_thresh: float = 0.5
    tracker_low_thresh: float = 0.1
    tracker_new_track_thresh: float = 0.6
    # How long a LOST track (the person missed by the detector: turned, hidden
    # behind furniture or another person) survives to be re-found with its own
    # id. Seconds of wall time, not tracker updates: it was 10 updates, i.e. 1 s
    # at the active detection rate but 5 s at the idle rate, and frames with
    # nobody in them did not count at all — so a track could outlive an empty
    # room indefinitely and be inherited by the next person at that spot.
    tracker_lost_secs: float = 2.0
    tracker_match_thresh: float = 0.8
    tracker_proximity_thresh: float = 0.5    # appearance is vetoed below this IoU
    tracker_appearance_thresh: float = 0.25  # max appearance distance to fuse
    tracker_with_reid: bool = True           # fuse OSNet appearance into association
    # (Appearance used to be gated on a HEAD-COUNT here. Superseded by the
    #  proximity gate above — tracker_appearance_proximity_* — because two
    #  people at opposite ends of a room need no appearance to associate.)

    # ---- Target lock manager (occlusion-safe single-target follow) --
    # IoU above which the target is considered occluded by another person — the
    # lock is then FROZEN (identity not updated, adaptive capture paused so the
    # intruder can't poison the gallery) until they separate.
    target_occlusion_iou: float = 0.30
    # Freeze the lock the moment ANOTHER person is merely NEAR the target, not
    # only once boxes overlap: a padded crop of the target already contains a
    # close neighbour's pixels, so verifying / learning / pushing recency then
    # would file that neighbour under the recipient. While frozen the lock is
    # HELD on the tracker's own appearance-fused association (BoT-SORT), and
    # verification resumes the instant they separate. This is the same solitude
    # radius adaptive capture uses (reid_adaptive_solitude_frac).
    target_proximity_freeze: bool = True
    # Verified mismatches (target track scores below threshold while NOT occluded)
    # needed before the lock is released — so we drop a bad lock fast instead of
    # riding it until the TTL on the wrong person.
    target_mismatch_release_checks: int = 2
    # On reappearance after a lost track, a candidate must be within this many
    # body-widths of the target's last known position to be eligible (spatial
    # gate) on top of the appearance match.
    target_reacquire_max_dist_frac: float = 6.0
    # Premium re-find (acquire / reacquire), precision over recall by design:
    #   * a NEW lock needs a stronger score than steady-state verify (a wrong
    #     acquire is far more expensive than briefly holding no lock);
    #   * the winning track must beat the runner-up TRACK by a clear margin, so a
    #     look-alike scoring the same as the recipient locks NOBODY — we keep
    #     searching rather than pick one of two;
    #   * a candidate that looks more like a KNOWN bystander (auto-negative pool)
    #     than like the recipient is vetoed outright.
    reid_acquire_min_score: float = 0.60     # bar to take a NEW lock (>= verify bar)
    reid_target_pick_margin: float = 0.05    # winner must beat 2nd track by this
    reid_negative_veto_margin: float = 0.05  # veto if neg-score exceeds fused by this
    # After the target's track is lost on a camera, keep trying the fast
    # spatially-gated same-camera reacquire for this long; past it, forget the
    # per-camera memory so a later look-alike near the old spot cannot inherit
    # the lock — the clean gallery acquire takes over instead.
    target_reacquire_ttl_secs: float = 8.0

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

    # ---- Night rule set (config/scene_rules.py) ---------------------
    # Every camera runs ONE engine with TWO complete rule sets. The day set is
    # every setting as declared in this file; the night set is a clone of it in
    # which each night_<name> below replaces <name> — on an infrared camera
    # only (env NIGHT_<NAME>). Anything without a night_ twin is inherited, so
    # the night set is always complete, and tuning the dark never moves a
    # daytime number. To tune another rule for the night, add its night_ twin.
    #
    # Identity data follows the modality by itself: the IR gallery holds every
    # enrollment crop re-embedded as luminance only (built automatically) plus
    # real infrared looks learned live; an IR query is matched against the IR
    # gallery only, a colour query against the colour gallery only.
    #
    # Lock bars, measured on the bench at night (133 infrared stranger crops vs
    # the infrared gallery): acquire 0.60 let 23.3% through, 0.75 none
    # (recipient 97.6% — from enrollment photos made monochrome, so optimistic);
    # match 0.65 = 9.0%. The context lock below still covers a recipient the
    # model cannot vouch for in the dark.
    night_reid_match_threshold: float = 0.65
    night_reid_acquire_min_score: float = 0.75
    # The infrared gallery / recency / negative pool learn ONLY from a lock
    # whose identity was established by a gallery match at least this strong on
    # that very track and never broken since (e.g. verified in lamplight and
    # carried by the tracker when the lights went out), in solitude. Above every
    # infrared stranger score measured (max 0.75).
    night_reid_adaptive_min_score: float = 0.85
    # Hold an uncontradicted lock and rejoin one person re-detected in place;
    # context identity for the only person in the home; hold visitor snapshots
    # while the recipient is located nowhere (the policies are described with
    # their day values below).
    night_lock_hold_uncontradicted: bool = True
    night_lock_context_identity: bool = True
    night_visitor_hold_unlocated: bool = True
    # Crop sharpness after a light denoise: infrared sensor noise inflates the
    # Laplacian variance and would pass a smear as "sharp" (a smear scores
    # 55-208 raw by day vs 1.6-5.9 denoised in IR).
    night_crop_sharpness_denoise: bool = True
    night_crop_min_sharpness: float = 8.0
    # Faces are not used in the dark (no infrared face data yet).
    night_face_enabled: bool = False

    # ---- Face identity (the clothing-independent cue) ---------------
    # Body ReID matches mostly on clothes: at the 0.80 bar it recognised the
    # recipient in a DIFFERENT outfit only 31% of the time, and some strangers in
    # similar clothes still reach 0.8+. The face is independent evidence and the
    # primary cue: a face that confirms the recipient locks them in any clothes;
    # the body and the tracker carry the lock between face looks.
    # Pipeline (reid/face_identity.py): the head-and-shoulders of a track, from
    # the NATIVE frame -> YuNet 2022mar (MIT, device OpenCV) -> 5 landmarks ->
    # aligned to the ArcFace template -> AuraFace (fal/AuraFace-v1: ResNet100
    # ArcFace, Apache-2.0, trained on commercially usable data; TensorRT, ~9 ms).
    # YuNet 2023mar on TensorRT, with the region enlarged 4x first, was measured
    # against it on 261 people in live 4K frames (2026-09-29): usable faces 73
    # (2022) vs 39-55 (2023, any threshold / zoom), and 2023's extra finds at
    # lower thresholds were mostly the backs of heads. 2022 stays.
    # AuraFace replaced SFace after an A/B on the bench (2026-09-24, 40 recipient
    # vs 430 stranger faces): recipient-p5 vs strongest-stranger gap 0.026 SFace,
    # 0.067 AuraFace. Colour only (no night face data yet).
    # Back ON 2026-09-29 (the user's call: face first). It was switched off on
    # 2026-09-24 because ONE turned face could veto the recipient (6 of 6 lock
    # drops with the body at 0.89-0.90). Now a single look never decides:
    # evidence is the recipient's looks over face_max_age_secs, only usable looks
    # count (size + turn below), a veto needs face_veto_min_looks usable looks
    # that all fail, a confirmation face_confirm_min_looks that pass.
    face_enabled: bool = True
    face_detector_path: str = "models/face/face_detection_yunet_2022mar.onnx"
    face_recognizer_onnx_path: str = "models/face/auraface_glintr100.onnx"
    face_recognizer_path: str = "models/face/auraface_glintr100.engine"
    # Pinned to exact upstream revisions and checked by SHA-256 when setup fetches
    # them (setup/export_models.py builds the recognizer engine on the device).
    # YuNet 2022mar: the last release the device's OpenCV 4.5.4 accepts.
    face_detector_url: str = (
        "https://media.githubusercontent.com/media/opencv/opencv_zoo/"
        "c97242ce7f2a554e288b50eabd9f5df957e78801/models/face_detection_yunet/"
        "face_detection_yunet_2022mar.onnx")
    face_detector_sha256: str = (
        "50ef07f702a31741ca46a4c0d947773b64143b9362780237bf0d427d6c79bab7")
    face_recognizer_url: str = (
        "https://huggingface.co/fal/AuraFace-v1/resolve/"
        "af6d057c9b0ec4071d4c49c80e3539258798b609/glintr100.onnx")
    face_recognizer_sha256: str = (
        "a7933ea5330113b01c9b60351d8f4c33003f145d8470ac5f0e52ee2effe25c60")
    # A USABLE look (native pixels / turn). The recipient's own looks on the bench
    # (2026-09-24): 0.17, 0.24, 0.29 at 35-47 px — all below the veto bar — and
    # 0.31 at 94 px, 0.42-0.60 at >= 110 px. 64 px sits in the gap: small faces
    # never vote. Turn = the nose's offset from the eyes' midpoint in eye-
    # distances: 0 frontal, 0.4 ~ 30-35 degrees (the usual recognition limit).
    face_min_px: float = 64.0
    face_max_yaw_ratio: float = 0.4
    face_enroll_min_px: float = 40.0   # enrollment photos (a close, deliberate look)
    # AuraFace cosine bars, set from the JOINT body+face test on the bench
    # (2026-09-24, production code, 710 stranger crops, the recipient in both
    # outfits). Strangers p95 0.36, max 0.47; recipient p5 0.47, lowest 0.313:
    #   confirm 0.50, veto 0.20  strangers 0.00%  recipient same 97.6%, other 78.6%
    #   veto 0.30  strangers vetoed 71.4%  recipient wrongly vetoed 0%
    #   veto 0.35  strangers vetoed 93.9%  recipient wrongly vetoed 2.8%
    face_confirm_score: float = 0.50
    face_veto_score: float = 0.30
    # A NEW lock with a readable face needs that face to vouch (best look >=
    # this), not merely not-veto: live Q&A 2026-09-24, a stranger in the
    # recipient's colours scored body 0.86-0.95 with face 0.23-0.30.
    face_acquire_score: float = 0.40
    # How many usable looks decide. Confirm: 2 passing looks (one lucky look of a
    # stranger never locks). Veto: 3 usable looks, ALL below the veto bar (the
    # recipient reaches >= 0.42 within a few good looks).
    face_confirm_min_looks: int = 2
    face_veto_min_looks: int = 3
    # After a face says "not the recipient", that track is locked again only on
    # a confirming face, for this long (stops the veto/re-lock flicker).
    face_veto_hold_secs: float = 60.0
    face_max_age_secs: float = 10.0    # looks older than this are forgotten
    # When to look. While the recipient is SEARCHED for on a camera, the tracks
    # there are looked at round-robin, at most face_search_max_per_tick per ReID
    # tick. Once locked, the target (and any body look-alike) is re-checked only
    # every face_recheck_secs — the tracker carries identity in between. While
    # searching, a person whose last look found no usable face waits as long.
    face_search_max_per_tick: int = 3
    face_recheck_secs: float = 3.0
    # ---- Scene policies: DAY values (the night set turns them on) -----
    # A lock that stops matching is released after
    # target_mismatch_release_checks — by day a mismatch is evidence. With this
    # on, "stops matching" is read as the model being blind, not a different
    # person: the lock is HELD on the tracker's continuity unless something
    # positively CONTRADICTS it (another enrolled person matches, or the look is
    # a known non-target), and ONE person re-detected right where the target
    # vanished rejoins it.
    lock_hold_uncontradicted: bool = False
    # Context identity: if exactly ONE person is visible in the whole home, the
    # recipient is not locked anywhere else, and that person has been seen
    # steadily and has moved (night_context_* below) without contradicting the
    # recipient's looks, they are taken to be the recipient (identity basis
    # "context", shown as such). Such a lock never teaches the gallery.
    lock_context_identity: bool = False
    # An unidentified person's visitor snapshot is held while the recipient is
    # located nowhere — they may BE the recipient, unrecognised.
    visitor_hold_unlocated: bool = False
    # Measure crop sharpness after a light denoise (see the night set).
    crop_sharpness_denoise: bool = False
    # Context identity parameters (used wherever lock_context_identity is on).
    night_context_min_track_secs: float = 3.0
    # ... and every other camera must have tracked NOBODY for this long.
    night_context_others_empty_secs: float = 10.0
    # ...and must have MOVED (centre or height shifted by this fraction of its
    # size) — the known night phantom, a white chair the IR gain lifts into a
    # steady "person", never does. Draw an ignore zone over a chair that keeps
    # firing (detection drops it before anything else sees it).
    night_context_min_move_frac: float = 0.15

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
    # varies with load, and is pose_locked_fps once the target is locked).
    posture_confirm_secs: float = 0.4
    # A posture CHANGE is only announced (standing_up, sitting_down, walking_
    # started/stopped — each a cloud snapshot) once the new posture has held
    # this long. The classifier's own confirmations above count FRAMES, i.e. a
    # fraction of a second at pose rate, so someone pausing between steps
    # flipped WALKING<->STANDING every second (2026-09-23: 77 walking events,
    # 1-2 s apart). Seconds, not frames, so it means the same at any POSE_FPS.
    # Narration only — falls, stillness and location read the live posture.
    posture_event_dwell_secs: float = 3.0
    fall_torso_angle_deg: float = 60.0              # > = horizontal
    fall_confirmation_frames: int = 3
    # ...lasting at least this long (a few hundred ms of horizontal torso, not a
    # single frame or a burst of them) — together with the hip drop below.
    fall_confirm_secs: float = 0.4
    fall_cooldown_secs: float = 30.0
    # ---- Fall: detection IS the alert (prioritised, no wait) ---------
    # A confirmed FALLEN label (fall_confirmation_frames of ~horizontal torso)
    # whose head is at/near the ground raises the fall alert the instant it is
    # seen — no post-fall immobility wait, because a person who fell is a fall
    # to report whether or not they then lie still. The near-floor test is the
    # one discriminator that separates a fall (head drops to the floor) from
    # bending over (torso horizontal, head still high).
    # Floor reference: a zone whose name contains this keyword marks the ground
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
    # Furniture zones give a height reference: a fall also counts when the body
    # drops BELOW the height of nearby furniture (table/chair/bed/counter) — the
    # "whole body lower than a table/chair/bed" rule. Draw these as named zones.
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
    # swap. rest_zone_keywords: a fall whose foot point is inside a zone whose
    # name contains one of these is treated as intentional lying (not an alarm).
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
    rest_zone_keywords: str = "bed,couch,sofa,recliner,chair,bench,lounge"
    # Room-to-room moves (LocationRule): after the recipient leaves view,
    # the previous room stays valid as the transition origin for this long (an
    # uncovered hallway between two cameras) — beyond it the trail is dropped
    # and the next sighting starts fresh with no transition event.
    room_transition_max_gap_secs: float = 600.0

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
    # Externally-reachable base for the live links sent to the app server. In the
    # fleet model this is the shared domain fronted by the cloud Caddy, e.g.
    # https://edge.ceravishealth.in — TLS and the /<edge_id> path routing are
    # terminated upstream, so the link is <base>/<edge_id>/<cam>/whep with NO
    # port. Blank = LAN-direct: auto-derive from the host the browser used and hit
    # MediaMTX's WebRTC port on the device. Fleet mode requires edge_id set too.
    device_stream_base: str = ""
    # ALERT + snapshot event types (recipient-gated). Falls + the CRITICAL
    # no-motion welfare alert.
    cloud_alert_event_types: str = "fall,no_motion"
    cloud_alert_recipient_only: bool = True
    cloud_alert_severities: str = "critical,warning"   # fallback if event_types is blank
    # Snapshot-ONLY event types (no saveAlert): posture transitions, the two
    # long-dwell bursts (no_motion_snapshot / no_transition_snapshot), and the
    # recipient's zone/room moves (area_transition / room_transition).
    cloud_snapshot_event_types: str = (
        "standing_up,sitting_down,walking_started,walking_stopped,"
        "no_motion_snapshot,no_transition_snapshot,"
        "area_transition,room_transition,"
        "visitor_motion_snapshot")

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
    # Every event-path upload (saveAlert + its saveSnapshot stills and fall
    # clips) is SENT LIVE the moment it is raised, side by side. Only a failed
    # send is kept in SQLite on the SSD, and kept uploads go FALLS FIRST, then
    # oldest first, as soon as any app-server call is answered again (a
    # recordingEvent, an upload, the status beat) — so a network outage delays
    # delivery instead of losing the incident. A kept job's media is deleted only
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

    # ---- Target motion detector (rules/target_motion.py) -------------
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
