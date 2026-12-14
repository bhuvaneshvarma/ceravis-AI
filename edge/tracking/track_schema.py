from __future__ import annotations

from datetime import datetime

from pydantic import BaseModel

from detection.detection_schema import BoundingBox


class Track(BaseModel):
    """
    Single tracked person at one frame.

    track_id is stable within a camera over time.
    """
    track_id: int
    camera_id: str
    frame_id: int
    timestamp: datetime
    bbox: BoundingBox
    confidence: float
    # Born from a box below tracker_new_track_thresh that stayed in place (a
    # person first seen already lying). It counts as a person only once a
    # skeleton has been found in it (RuleContext.is_person): a chair or a coat
    # that scores the same never shows one.
    weak_born: bool = False
    # Held right now by a box under the camera's person bar (the tracker's
    # low stage: a body mid-fall or lying the detector is unsure of). It
    # counts as a person only while skeletons keep being found in it
    # (RuleContext.is_person): a person stays one, a chair the box slid onto
    # never becomes one.
    unsure: bool = False


class TrackResult(BaseModel):
    """All tracks for a frame."""
    camera_id: str
    frame_id: int
    timestamp: datetime
    tracks: list[Track]
