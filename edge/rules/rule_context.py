from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from common.freshness import TRACK_FRESH_SECS, is_fresh
from detection.detection_buffer import DetectionBuffer
from ingestion.frame_buffer import FrameBuffer
from pose.pose_buffer import PoseBuffer
from pose.posture_buffer import PostureBuffer
from pose.posture_classifier import Posture, PostureTracker
from tracking.track_buffer import TrackBuffer
from tracking.track_schema import Track


@dataclass(slots=True)
class PersonSighting:
    camera_id: str
    track: Track
    posture: Posture
    keypoints: list | None


@dataclass(slots=True, frozen=True)
class RuleContext:
    frames: FrameBuffer
    detections: DetectionBuffer
    tracks: TrackBuffer
    poses: PoseBuffer
    postures: PostureBuffer
    posture_tracker: PostureTracker

    def fresh_tracks(self, now: datetime,
                     max_age_secs: float = TRACK_FRESH_SECS):
        return {cam: res for cam, res in self.tracks.get_all().items()
                if is_fresh(res.timestamp, now, max_age_secs)}

    UNSURE_SKELETON_SECS = 5.0

    def is_person(self, camera_id: str, track: Track) -> bool:
        if track.unsure:
            return self.posture_tracker.posed_within(
                camera_id, track.track_id, track.timestamp, self.UNSURE_SKELETON_SECS)
        return not track.weak_born or self.posture_tracker.seen(camera_id, track.track_id)

    def people(self, now: datetime,
               max_age_secs: float = TRACK_FRESH_SECS) -> list[PersonSighting]:
        out: list[PersonSighting] = []
        for camera_id, result in self.fresh_tracks(now, max_age_secs).items():
            for t in result.tracks:
                if not self.is_person(camera_id, t):
                    continue
                rec = self.postures.get(camera_id, t.track_id)
                out.append(PersonSighting(
                    camera_id=camera_id, track=t,
                    posture=rec.posture if rec is not None else Posture.UNKNOWN,
                    keypoints=self.keypoints(camera_id, t.track_id)))
        return out

    def keypoints(self, camera_id: str, track_id: int):
        pr = self.poses.get(camera_id)
        if pr is None:
            return None
        for pose in pr.poses:
            if pose.track_id == track_id and len(pose.keypoints) >= 17:
                return pose.keypoints
        return None
