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
    """One person seen right now. Every rule reads people through this."""
    camera_id: str
    track: Track
    posture: Posture              # label from the posture buffer (UNKNOWN if none)
    keypoints: list | None        # this person's 17-point pose, when available


@dataclass(slots=True, frozen=True)
class RuleContext:
    """All buffers a rule may inspect — passed once per tick.

    Everyone is "a person": nobody is singled out, so a rule covers everyone it
    sees — a fall or a stillness by anyone, on any camera."""
    frames: FrameBuffer
    detections: DetectionBuffer
    tracks: TrackBuffer
    poses: PoseBuffer
    postures: PostureBuffer
    posture_tracker: PostureTracker

    def fresh_tracks(self, now: datetime,
                     max_age_secs: float = TRACK_FRESH_SECS):
        """Per-camera TrackResults younger than max_age_secs (see
        common.freshness: idle cameras keep stale buffers forever)."""
        return {cam: res for cam, res in self.tracks.get_all().items()
                if is_fresh(res.timestamp, now, max_age_secs)}

    # A track held by a box under the person bar (Track.unsure) is a person
    # only with a skeleton found in it this recently.
    UNSURE_SKELETON_SECS = 5.0

    def is_person(self, camera_id: str, track: Track) -> bool:
        """A track is a person — except one born from a weak box (a person
        first seen lying, see Track.weak_born) in which no skeleton has been
        found yet: until then it may be a chair or a coat; and one held right
        now by a box under the person bar (Track.unsure) with no skeleton
        found in it for UNSURE_SKELETON_SECS."""
        if track.unsure:
            return self.posture_tracker.posed_within(
                camera_id, track.track_id, track.timestamp, self.UNSURE_SKELETON_SECS)
        return not track.weak_born or self.posture_tracker.seen(camera_id, track.track_id)

    def people(self, now: datetime,
               max_age_secs: float = TRACK_FRESH_SECS) -> list[PersonSighting]:
        """Everyone seen right now, on every camera with a fresh track set."""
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
        """This person's 17 COCO keypoints on this camera, or None. The pose
        runner files each skeleton under the track it belongs to."""
        pr = self.poses.get(camera_id)
        if pr is None:
            return None
        for pose in pr.poses:
            if pose.track_id == track_id and len(pose.keypoints) >= 17:
                return pose.keypoints
        return None
