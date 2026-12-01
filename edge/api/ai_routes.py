from __future__ import annotations


from fastapi import APIRouter, Request
from pydantic import BaseModel

from common import ai_switch
from common.freshness import TRACK_FRESH_SECS, is_fresh
from ingestion import illumination
from common import clock


router = APIRouter(prefix="/api/v1/ai", tags=["AI"])


class SwitchBody(BaseModel):
    on: bool


@router.get("/switch")
def ai_switch_state():
    """Is the AI watching — and if not, why: no care recipient signed in, or
    switched off on this device (common/ai_switch.py). The header of every
    page shows it."""
    return ai_switch.state()


@router.put("/switch")
def ai_switch_set(body: SwitchBody):
    """Switch the AI on or off (kept across restarts). Off: nobody is watched
    — no falls, no no-motion, no snapshots — until it is switched on again.
    Cameras, live view and person-triggered recording keep working: the
    detector still runs for the recorder (owner, 2026-11-30)."""
    return ai_switch.set_operator(body.on)


@router.get("/state")
def ai_state(request: Request, camera_id: str | None = None):
    """
    Live AI state per camera, merged from the pipeline buffers:
    tracked boxes + posture classification, for everyone.

    The monitor UI polls this a few times per second and draws each person's
    marker on a transparent canvas over the WebRTC <video> client-side — no
    frame ever passes through this process, so it costs no GPU and no CPU.
    """
    state = request.app.state
    tracks_by_cam = state.track_buffer.get_all()
    postures = state.posture_buffer.get_all()
    detections = state.detection_buffer.get_all()
    # The AI's OWN decoded frame size — the coordinate space bboxes live in. The
    # monitor scales the overlay dot by THIS, not by the <video> element's width:
    # when the AI reads a different-resolution stream than the browser shows
    # (e.g. a camera whose main stream is HEVC), the two differ and a dot scaled
    # by the video width lands in the wrong place.
    cam_mgr = getattr(state, "camera_manager", None)
    frame_buf = getattr(cam_mgr, "frame_buffer", None) if cam_mgr else None

    # Union of cameras seen by detection and tracking, so the monitor can
    # tell "detector sees N people but tracker has 0" (a tracking problem)
    # apart from "detector sees 0" (a detection problem).
    cams = set(tracks_by_cam) | set(detections)
    now = clock.now()
    out: dict = {}
    for cam in cams:
        if camera_id and cam != camera_id:
            continue
        result = tracks_by_cam.get(cam)
        det = detections.get(cam)
        cam_postures = postures.get(cam, {})
        # Idle cameras keep their last TrackResult forever — a stale one
        # would paint ghost boxes of someone who already left this room.
        # Same freshness rule as the rules.
        live = result is not None and is_fresh(result.timestamp, now,
                                               TRACK_FRESH_SECS)
        entries = []
        for t in (result.tracks if live else []):
            posture = cam_postures.get(t.track_id)
            entries.append({
                "track_id": t.track_id,
                "bbox": [t.bbox.x1, t.bbox.y1, t.bbox.x2, t.bbox.y2],
                "confidence": round(t.confidence, 3),
                "posture": posture.posture.value if posture else None,
                "posture_confidence":
                    round(posture.confidence, 2) if posture else None,
            })
        fd = frame_buf.get(cam) if frame_buf else None
        out[cam] = {
            "frame_id": (result.frame_id if result
                         else (det.frame_id if det else 0)),
            "timestamp": (result.timestamp.isoformat() if result
                          else (det.timestamp.isoformat() if det else "")),
            "detections": len(det.detections) if det else 0,
            # The coordinate space `bbox` is in — the monitor scales the dot by
            # this so it lands correctly even when the AI and the browser see
            # different stream resolutions. null falls back to the video width.
            "frame_w": fd.width if fd else None,
            "frame_h": fd.height if fd else None,
            # Colour or infrared (night vision) right now, and the evidence.
            "illumination": illumination.describe(cam),
            "tracks": entries,
        }
    return out


# How the AI decodes each camera is shown on the ui-testing AI monitor ONLY
# (owner, 2026-12-02): not in /system/status, the health report, the camera
# list, the status CLI or the per-minute log line - nothing else shows or sends
# it. (The reader still logs, on the device only, when it reconnects to catch up
# or to get the GPU decoder back.)
# A camera still on the CPU after this long is flagged there: the CPU does not
# keep up with every stream (bench, 2026-12-01: ~17 of the 4K H.265 camera's 25
# frames a second), so its AI may run behind live.
_CPU_WARN_SECS = 300.0


@router.get("/decoders")
def ai_decoders(request: Request):
    """Per camera, for the ui-testing AI monitor only: the decoder the AI uses
    (hw-gst-<codec> on the GPU; sw-gst-<codec> or ffmpeg on the CPU), how far
    its frames run behind live (measured on FFmpeg, which hands frames over in
    order), how long it has been on the CPU where the GPU is expected, and a
    warning once that passes _CPU_WARN_SECS. The figures are the reader's own
    (ingestion/rtsp_reader.py)."""
    mgr = getattr(request.app.state, "camera_manager", None)
    readers = mgr.stream_registry.get_all() if mgr is not None else {}
    out: dict = {}
    for cam, reader in readers.items():
        decoder = getattr(reader, "decoder", None)
        behind = getattr(reader, "behind_secs", None)
        cpu = getattr(reader, "cpu_decoding_secs", None)
        warning = None
        if cpu is not None and cpu >= _CPU_WARN_SECS:
            warning = (f"decoded on the CPU for {cpu / 60:.0f} min - the GPU decoder is "
                       f"not available, so the AI may run behind live")
        out[cam] = {
            "decoder": decoder,
            "on": None if decoder is None else "GPU" if decoder.startswith("hw-gst") else "CPU",
            "behind_secs": None if behind is None else round(behind, 1),
            "cpu_secs": None if cpu is None else int(cpu),
            "warning": warning,
        }
    return out
