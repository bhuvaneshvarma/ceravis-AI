#!/usr/bin/env python3
"""
Replay a video through the REAL pipeline, as if it were a camera.

    python3 tools/replay.py VIDEO|FOLDER [...] [--mirror] [--rooms A,B] [--out DIR]

Run from edge/ on a device with the TensorRT engines (the bench). Each video
becomes a camera ("REPLAY1", "REPLAY2", …) played at real-time speed: the
feeder publishes the frame the clock has reached, so when the GPU is busy
frames are skipped exactly as a live camera's are. Behind it run the
production components themselves — DetectionRunner (YOLO26 + ignore zones),
TrackingRunner (BoT-SORT), PoseRunner (pose + posture + the fall machine) and
the RuleEngine with the EventEnricher (falls, no-motion, posture, moves,
person moving, the alert wording). Nothing is sent anywhere: there is no cloud
publisher, no recording, no MediaMTX, and all data (events DB, snapshots) goes
to a fresh folder under --out, never the device's own data.

--mirror flips every frame left-right (a valid new scene: the same movements
seen from the other side; up-down flips are not real scenes). --rooms names the
room of each video in order ("Living room,Lounge"), so two clips of one walk
replay as two cameras and room moves, zones and room-named texts are tested.

A FOLDER is a camera's recorded segments as the device writes them
(<data>/recordings/<CAMERA>-aac/2026-11-28_19-22-54-155497.ts): each segment
plays at its real time on ONE clock shared by every camera, and between
segments (nothing was recorded: nobody was there) the camera shows nothing —
so a walk from one room to the next replays with its true timing.

The night-vision monitor (ingestion/illumination.py) watches the replayed
frames as it watches a camera's, so an infrared clip runs the NIGHT rule set
and a colour clip the DAY one; the timeline marks each camera "IR" while it is
on infrared. (It reads the image only; replay cameras have no ONVIF.)

The report also MEASURES, per camera and per light (colour / infrared), the
numbers night values are chosen from: every person box's detector confidence
and every skeleton's torso keypoint confidence (shoulders + hips — what the
fall test reads), as percentiles.

Prints one line per second of video (people seen, their postures; "#7?" is a
track born from a weak box that the rules do not count until a skeleton is
found in it) and every event as it fires; writes report.json (timeline, events, pipeline speed) and
keeps each event's snapshot in --out.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path

# Everything this run writes goes to its own folder, never the device's data:
# set before ANY project import reads the settings.
_OUT = None
for i, a in enumerate(sys.argv):
    if a == "--out" and i + 1 < len(sys.argv):
        _OUT = Path(sys.argv[i + 1])
_OUT = (_OUT or Path(tempfile.mkdtemp(prefix="ceravis-replay-"))).resolve()
(_OUT / "data").mkdir(parents=True, exist_ok=True)
os.environ["DATA_DIR"] = str(_OUT / "data")
os.environ["CERAVIS_LAYOUT_FILE"] = os.devnull          # no device layout file
os.environ["ILLUMINATION_ONVIF"] = "false"              # replay cameras are files
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import cv2                                              # noqa: E402

from common import clock                                # noqa: E402
from common.freshness import TRACK_FRESH_SECS, is_fresh  # noqa: E402
from config.camera_config import CameraConfig            # noqa: E402
from detection.detection_buffer import DetectionBuffer  # noqa: E402
from detection.detection_runner import DetectionRunner  # noqa: E402
from events.event_bus import EventBus                   # noqa: E402
from events.event_enricher import EventEnricher         # noqa: E402
from ingestion import illumination                      # noqa: E402
from ingestion.frame_buffer import FrameBuffer          # noqa: E402
from monitoring.pipeline_metrics import MetricsRegistry  # noqa: E402
from pose.pose_buffer import PoseBuffer                 # noqa: E402
from pose.pose_runner import PoseRunner                 # noqa: E402
from pose.posture_buffer import PostureBuffer           # noqa: E402
from rules.rule_context import RuleContext              # noqa: E402
from rules.rule_engine import RuleEngine                # noqa: E402
from schemas.cameras import Camera, room_id              # noqa: E402
from tracking.track_buffer import TrackBuffer           # noqa: E402
from tracking.tracking_runner import TrackingRunner     # noqa: E402


_SEGMENT_NAME = "%Y-%m-%d_%H-%M-%S-%f"              # the recorder's segment names


def segments(path: Path) -> list[tuple[datetime | None, Path]]:
    """(real start, file) of each piece of a camera: one video file (no start
    of its own), or a folder of recorded segments in time order."""
    if not path.is_dir():
        return [(None, path)]
    out = []
    for f in sorted(path.glob("*.ts")) + sorted(path.glob("*.mp4")):
        try:
            out.append((datetime.strptime(f.stem, _SEGMENT_NAME), f))
        except ValueError:
            raise SystemExit(f"{f.name}: not a recorded segment name") from None
    if not out:
        raise SystemExit(f"{path}: no segments")
    return sorted(out)


_TORSO = (5, 6, 11, 12)                               # COCO shoulders + hips


class Measures:
    """Box and torso-keypoint confidence, per (camera, light), one sample per
    new frame the detector or the pose model produced."""

    def __init__(self) -> None:
        self.boxes: dict[tuple[str, str], list[float]] = {}
        self.torso: dict[tuple[str, str], list[float]] = {}
        self._det_frame: dict[str, int] = {}
        self._pose_frame: dict[str, int] = {}

    def sample(self, detections: DetectionBuffer, poses: PoseBuffer) -> None:
        for cam, res in detections.get_all().items():
            if self._det_frame.get(cam) == res.frame_id:
                continue
            self._det_frame[cam] = res.frame_id
            key = (cam, "ir" if illumination.is_ir(cam) else "colour")
            self.boxes.setdefault(key, []).extend(
                float(d.confidence) for d in res.detections)
        for cam, res in poses.get_all().items():
            if self._pose_frame.get(cam) == res.frame_id:
                continue
            self._pose_frame[cam] = res.frame_id
            key = (cam, "ir" if illumination.is_ir(cam) else "colour")
            for pose in res.poses:
                if len(pose.keypoints) >= 17:
                    self.torso.setdefault(key, []).append(
                        sum(pose.keypoints[i].confidence for i in _TORSO) / len(_TORSO))

    @staticmethod
    def _pct(values: list[float]) -> dict:
        if not values:
            return {"n": 0}
        v = sorted(values)
        at = lambda q: round(v[min(len(v) - 1, int(q * len(v)))], 3)  # noqa: E731
        return {"n": len(v), "p10": at(0.10), "p50": at(0.50), "p90": at(0.90)}

    def report(self) -> list[dict]:
        keys = sorted(set(self.boxes) | set(self.torso))
        return [{"camera": cam, "light": light,
                 "box_confidence": self._pct(self.boxes.get((cam, light), [])),
                 "torso_keypoint_confidence": self._pct(self.torso.get((cam, light), []))}
                for cam, light in keys]


class VideoCamera(threading.Thread):
    """Publishes the frame the wall clock has reached, like a camera. Its
    pieces play at their offsets on the run's shared clock (0 for a single
    video); between them it publishes nothing, like a room nobody is in."""

    def __init__(self, path: Path, camera_id: str, frames: FrameBuffer,
                 mirror: bool, pieces: list[tuple[float, Path]]) -> None:
        super().__init__(daemon=True, name=f"replay-{camera_id}")
        self.path, self.camera_id, self.frames, self.mirror = path, camera_id, frames, mirror
        self.pieces = []                           # (offset s, file, fps, duration s)
        for offset, f in pieces:
            cap = cv2.VideoCapture(str(f))
            if not cap.isOpened():
                raise SystemExit(f"cannot open {f}")
            fps = cap.get(cv2.CAP_PROP_FPS) or 25.0
            n = cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0
            cap.release()
            self.pieces.append((offset, f, fps, n / fps if n > 0 else None))
        self.fps = self.pieces[0][2]
        last = self.pieces[-1]
        self.duration = last[0] + last[3] if last[3] else None
        self.position = 0.0                        # seconds reached on the shared clock
        self.published = 0
        self.done = threading.Event()

    def run(self) -> None:
        t0, fid = time.monotonic(), 0
        for offset, f, fps, _ in self.pieces:
            while time.monotonic() - t0 < offset:  # a gap: nothing recorded
                self.position = time.monotonic() - t0
                time.sleep(0.05)
            cap, index = cv2.VideoCapture(str(f)), -1
            start = t0 + offset
            while True:
                want = int((time.monotonic() - start) * fps)
                frame, ended = None, False
                while index < want:                # skip what the clock passed
                    ok, img = cap.read()
                    if not ok:
                        ended = True
                        break
                    index += 1
                    frame = img
                if frame is not None:
                    if self.mirror:
                        frame = cv2.flip(frame, 1)
                    fid += 1
                    self.position = offset + index / fps
                    self.frames.update(self.camera_id, frame, fid, clock.now(), fps)
                    self.published += 1
                if ended:
                    break
                time.sleep(max(0.0, (index + 1) / fps - (time.monotonic() - start)))
            cap.release()
        self.done.set()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    ap.add_argument("videos", nargs="+", type=Path)
    ap.add_argument("--mirror", action="store_true", help="flip every frame left-right")
    ap.add_argument("--out", type=Path, help="folder for the report and snapshots")
    ap.add_argument("--rooms", default="",
                    help="comma-separated room of each video, in order (default: none)")
    ap.add_argument("--settle", type=float, default=3.0,
                    help="seconds to keep the rules running after the videos end")
    args = ap.parse_args()

    frames, detections, tracks = FrameBuffer(), DetectionBuffer(), TrackBuffer()
    poses, postures = PoseBuffer(), PostureBuffer()
    metrics = MetricsRegistry()
    rooms = [r.strip() for r in args.rooms.split(",") if r.strip()]
    if rooms and len(rooms) != len(args.videos):
        raise SystemExit("--rooms needs one room per video")
    ids = []
    for i, p in enumerate(args.videos):
        if rooms:                       # a camera in that room, in this run's own data
            CameraConfig().add(Camera(room_name=rooms[i], rtsp_url=f"replay://{p.name}"))
            ids.append(room_id(rooms[i]))
        else:
            ids.append(f"REPLAY{i + 1}")
    # One clock for every camera: recorded segments play at their real offsets
    # from the earliest segment of the run.
    parts = [segments(p) for p in args.videos]
    starts = [when for pieces in parts for when, _ in pieces if when is not None]
    epoch = min(starts) if starts else None
    cams = [VideoCamera(p, ids[i], frames, args.mirror,
                        [(((when - epoch).total_seconds() if when else 0.0), f)
                         for when, f in parts[i]])
            for i, p in enumerate(args.videos)]
    if epoch is not None:
        print(f"recorded time: 0 s = {epoch:%Y-%m-%d %H:%M:%S}")

    detector = DetectionRunner(frames, detections, metrics_registry=metrics,
                               gate=lambda: True)       # no account here: always on
    tracker = TrackingRunner(detections, tracks, metrics_registry=metrics)
    pose = PoseRunner(frames, poses, tracks, postures, metrics_registry=metrics)
    bus = EventBus()
    events_q = bus.subscribe()
    ctx = RuleContext(frames=frames, detections=detections, tracks=tracks, poses=poses,
                      postures=postures, posture_tracker=pose.posture_tracker)
    engine = RuleEngine(ctx, bus, enricher=EventEnricher())
    light = illumination.IlluminationMonitor(frames)
    for runner in (light, detector, tracker, pose, engine):
        runner.start()
    for cam in cams:
        print(f"{cam.camera_id}: {cam.path.name} {cam.fps:.1f} fps"
              f"{f', {cam.duration:.0f} s' if cam.duration else ''}"
              f"{' (mirrored)' if args.mirror else ''}")
        cam.start()

    timeline, events = [], []
    measures = Measures()
    last_second, ended_at = -1, None
    while True:
        measures.sample(detections, poses)
        while not events_q.empty():
            e = events_q.get_nowait()
            at = {c.camera_id: round(c.position, 1) for c in cams}.get(e.camera_id)
            wall = (datetime.fromtimestamp(epoch.timestamp() + at).strftime("%H:%M:%S")
                    if epoch is not None and at is not None else None)
            row = {"video_s": at, "recorded_at": wall, "camera": e.camera_id,
                   "type": e.event_type,
                   "severity": e.severity, "text": (e.message or "").split("\n")[0],
                   "track": e.track_id, "snapshot": e.snapshot_path}
            events.append(row)
            print(f"  [{at:6.1f}s{' ' + wall if wall else ''}] {e.camera_id} "
                  f"EVENT {e.event_type} ({e.severity}) "
                  f"track {e.track_id} — {row['text']}")
        now = clock.now()
        second = int(max((c.position for c in cams), default=0))
        if second != last_second:
            last_second = second
            seen = {}
            for cam, res in tracks.get_all().items():
                if not is_fresh(res.timestamp, now, TRACK_FRESH_SECS):
                    continue
                per = postures.get_all().get(cam, {})
                seen[cam] = [{"track": t.track_id,
                              "posture": (per.get(t.track_id).posture.value
                                          if per.get(t.track_id) else "—"),
                              # a weak-born track the rules do not count yet
                              "person": ctx.is_person(cam, t)}
                             for t in res.tracks]
            ir = sorted(c.camera_id for c in cams if illumination.is_ir(c.camera_id))
            timeline.append({"video_s": second, "people": seen, "infrared": ir})
            summary = "  ".join(f"{cam}{' IR' if cam in ir else ''}: "
                                + (", ".join(f"#{p['track']}{'' if p['person'] else '?'} "
                                             f"{p['posture']}" for p in ppl) or "nobody")
                                for cam, ppl in sorted(seen.items())) or "nobody"
            print(f"{second:5d}s  {summary}")
        if all(c.done.is_set() for c in cams):
            ended_at = ended_at or time.monotonic()
            if time.monotonic() - ended_at >= args.settle:
                break
        time.sleep(0.1)

    for runner in (engine, pose, tracker, detector, light):
        runner.stop()
    for runner in (engine, pose, tracker, detector, light):
        join = getattr(runner, "join", None)
        if join is not None:
            join(5.0)
    speed = {m["name"]: m for m in metrics.snapshot_all()}
    report = {
        "videos": [{"camera": c.camera_id, "file": str(c.path), "fps": c.fps,
                    "duration_s": c.duration, "frames_published": c.published,
                    "mirrored": args.mirror, "light": illumination.describe(c.camera_id)}
                   for c in cams],
        "pipeline": speed, "measures": measures.report(),
        "events": events, "timeline": timeline,
    }
    (_OUT / "report.json").write_text(json.dumps(report, indent=1, default=str),
                                      encoding="utf-8")
    kinds = {}
    for e in events:
        kinds[e["type"]] = kinds.get(e["type"], 0) + 1
    print(f"\nevents: {kinds or 'none'}")
    for name, m in speed.items():
        print(f"{name}: {m.get('fps')} fps, {m.get('latency_ms_avg')} ms avg")
    for m in measures.report():
        b, t = m["box_confidence"], m["torso_keypoint_confidence"]
        print(f"{m['camera']} {m['light']}: boxes n={b['n']} p10/50/90="
              f"{b.get('p10')}/{b.get('p50')}/{b.get('p90')}  torso n={t['n']} "
              f"p10/50/90={t.get('p10')}/{t.get('p50')}/{t.get('p90')}")
    print(f"report: {_OUT / 'report.json'}  (snapshots under {_OUT / 'data'})")
    return 0


if __name__ == "__main__":
    code = main()
    sys.stdout.flush()
    sys.stderr.flush()
    # The report is written. Leave without the interpreter's teardown: the GPU
    # engines' native threads abort the process ("terminate called without an
    # active exception") when Python finalises around them.
    os._exit(code)
