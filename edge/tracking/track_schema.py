from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel

from detection.detection_schema import BoundingBox


class Track(BaseModel):
    track_id: int
    camera_id: str
    frame_id: int
    timestamp: datetime
    bbox: BoundingBox
    confidence: float
    weak_born: bool = False
    unsure: bool = False


class TrackResult(BaseModel):
    camera_id: str
    frame_id: int
    timestamp: datetime
    tracks: list[Track]
