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
    return ai_switch.state()


@router.put("/switch")
def ai_switch_set(body: SwitchBody):
    return ai_switch.set_operator(body.on)


@router.get("/state")
def ai_state(request: Request, camera_id: str | None = None):
    state = request.app.state
    tracks_by_cam = state.track_buffer.get_all()
    postures = state.posture_buffer.get_all()
    detections = state.detection_buffer.get_all()
    cam_mgr = getattr(state, "camera_manager", None)
    frame_buf = getattr(cam_mgr, "frame_buffer", None) if cam_mgr else None

    cams = set(tracks_by_cam) | set(detections)
    now = clock.now()
    out: dict = {}
    for cam in cams:
        if camera_id and cam != camera_id:
            continue
        result = tracks_by_cam.get(cam)
        det = detections.get(cam)
        cam_postures = postures.get(cam, {})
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
            "frame_w": fd.width if fd else None,
            "frame_h": fd.height if fd else None,
            "illumination": illumination.describe(cam),
            "tracks": entries,
        }
    return out
