#!/usr/bin/env python3
"""
Replay a video through the REAL pipeline, as if it were a camera.

    python3 tools/replay.py VIDEO|FOLDER [...] [--mirror] [--rooms A,B] [--out DIR]
                            [--annotate]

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

--annotate also writes <out>/<camera>.mp4 per camera, at 10 fps: the picture
with every person's box (green), track number and posture, their skeleton in
green lines with the spine (mid-hip to head) drawn thicker and every keypoint
as a dot, the camera's zones, a header (camera, video time, night vision) and
each event as it fires (6 s on screen) — what the AI saw, to audit by eye. A
box the rules do not count yet (a weak box with no skeleton, "#7?") is grey.
"""
from __future__ import annotations

import argparse
import bisect
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta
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
# A recorded clip has gaps by nature (nobody was there): they are not a camera
# fault, so the SYSTEM check (rules/system_rule.py) stays out of a replay.
os.environ["SYSTEM_ALERTS_ENABLED"] = "false"
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import cv2                                              # noqa: E402
import numpy as np                                      # noqa: E402

from common import clock                                # noqa: E402
from common.freshness import TRACK_FRESH_SECS, is_fresh  # noqa: E402
from common import zone_roles                            # noqa: E402
from config.camera_config import CameraConfig            # noqa: E402
from config.zone_config import ZoneConfig                # noqa: E402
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
# --annotate: posture colours (BGR), the COCO skeleton, event colours.
_GREEN = (0, 220, 0)                    # boxes and skeleton lines (owner, 2026-11-30)
_UNCOUNTED = (150, 150, 150)            # a box the rules do not count yet
_LIMBS = ((5, 7), (7, 9), (6, 8), (8, 10), (5, 6), (5, 11), (6, 12), (11, 12),
          (11, 13), (13, 15), (12, 14), (14, 16), (0, 5), (0, 6))
_SEVERITY_BGR = {"critical": (60, 60, 230), "warning": (0, 140, 255), "info": (200, 140, 40)}
_ASCII = str.maketrans({"·": "|", "→": "->", "—": "-", "–": "-", "“": '"', "”": '"', "’": "'"})


def _mid(kps, idx) -> tuple[int, int] | None:
    """The mean of the confident keypoints among idx, or None."""
    pts = [kps[i] for i in idx if kps[i].confidence > 0.3]
    if not pts:
        return None
    return (int(sum(k.x for k in pts) / len(pts)), int(sum(k.y for k in pts) / len(pts)))


def _plain(text: str) -> str:
    """The video font draws ASCII only: the texts' few other marks, mapped."""
    return text.translate(_ASCII).encode("ascii", "replace").decode("ascii")


def _load_labels(spec: str | None) -> list[tuple[str, datetime, datetime, str]]:
    """--labels FILE:DATE — what a person really did, to show beside what the AI
    saw: a JSON file {date: {"gt": [{camera, start, end, kind, note, id}, ...]}}
    (times on the camera's clock). Returns (camera, start, end, caption)."""
    if not spec:
        return []
    path, _, day = spec.rpartition(":")
    rows = json.load(open(path, encoding="utf-8"))[day]["gt"]
    d = datetime.strptime(day, "%Y-%m-%d")
    at = lambda h: datetime.combine(d, datetime.strptime(h, "%H:%M:%S").time())  # noqa: E731
    return [(g["camera"], at(g["start"]), at(g["end"]),
             f"{g.get('id', '')} {g['kind'].upper()} at {g['start']}: {_plain(g.get('note', ''))}")
            for g in rows]


class Annotator:
    """--annotate: one video per camera of what the AI saw — boxes, track
    numbers, postures, every keypoint (the head's too), the spine from the hips
    to the head, every event as it fires — at FPS and at REAL speed: a frame is
    repeated when the loop falls behind, and a gap in the recording shows as a
    dark frame, so the video's clock is the recording's. A bar above the
    picture keeps the camera's own clock visible; a panel below shows the
    events and, with --labels, what the person really did at that moment."""

    FPS, WIDTH, EVENT_SECS = 10, 1280, 6.0
    TOP, BOTTOM = 40, 130

    def __init__(self, out_dir: Path, labels=(), epoch: datetime | None = None) -> None:
        self.dir = out_dir
        self.writers: dict[str, cv2.VideoWriter] = {}
        self.events: list[tuple[float, str, str, str]] = []   # (monotonic, camera, severity, text)
        self._zones = ZoneConfig()
        self.labels, self.epoch = list(labels), epoch
        self._t0: dict[str, float] = {}                       # monotonic, each camera's first frame
        self._written: dict[str, int] = {}
        self._last: dict[str, np.ndarray] = {}

    def event(self, camera: str, severity: str | None, text: str) -> None:
        self.events.append((time.monotonic(), camera, severity or "info", _plain(text)))

    def frame(self, cam: "VideoCamera", frames: FrameBuffer, tracks: TrackBuffer,
              poses: PoseBuffer, postures: PostureBuffer, ctx: RuleContext) -> None:
        now = clock.now()
        fd = frames.get(cam.camera_id)
        if fd is None or not is_fresh(fd.timestamp, now, 1.0):
            self._dark(cam)                          # a gap: nothing on camera
            return
        img = fd.image.copy()
        h, w = img.shape[:2]
        s = max(1.0, w / 960.0)                      # line and text scale
        for z in self._zones.get_for_camera(cam.camera_id):
            poly = np.asarray(z.get("polygon") or [], np.int32)
            if len(poly) >= 3:
                ign = zone_roles.of(z) == zone_roles.IGNORED
                cv2.polylines(img, [poly], True, (80, 80, 240) if ign else (200, 200, 200),
                              max(1, int(s)))
                cv2.putText(img, _plain(z.get("zone_name", "")) + (" (ignored)" if ign else ""),
                            tuple(int(v) for v in poly[0]), cv2.FONT_HERSHEY_SIMPLEX,
                            0.5 * s, (220, 220, 220), max(1, int(s)))
        pr = poses.get(cam.camera_id)
        if pr is not None and is_fresh(pr.timestamp, now, 1.0):
            for pose in pr.poses:
                kps = pose.keypoints
                if len(kps) < 17:
                    continue
                for a, b in _LIMBS:
                    if kps[a].confidence > 0.3 and kps[b].confidence > 0.3:
                        cv2.line(img, (int(kps[a].x), int(kps[a].y)),
                                 (int(kps[b].x), int(kps[b].y)), _GREEN, max(2, int(2 * s)))
                # The spine: mid-hip to the head (nose, eyes, ears), thicker —
                # the body's axis the sit and fall rules read.
                spine = [_mid(kps, (11, 12)), _mid(kps, range(5))]
                if None not in spine:
                    cv2.line(img, spine[0], spine[1], _GREEN, max(3, int(4 * s)))
                for k in kps:
                    if k.confidence > 0.3:
                        cv2.circle(img, (int(k.x), int(k.y)), max(2, int(2 * s)), (0, 215, 255), -1)
        res = tracks.get(cam.camera_id)
        people = 0
        if res is not None and is_fresh(res.timestamp, now, 1.0):
            for t in res.tracks:
                rec = postures.get(cam.camera_id, t.track_id)
                posture = rec.posture.value if rec is not None else "unknown"
                person = ctx.is_person(cam.camera_id, t)
                people += person
                color = _GREEN if person else _UNCOUNTED
                p1, p2 = (int(t.bbox.x1), int(t.bbox.y1)), (int(t.bbox.x2), int(t.bbox.y2))
                cv2.rectangle(img, p1, p2, color, max(2, int(2 * s)))
                label = f"#{t.track_id}{'' if person else '?'} {posture.upper()}"
                (tw, th), _ = cv2.getTextSize(label, cv2.FONT_HERSHEY_SIMPLEX, 0.6 * s, max(1, int(s)))
                cv2.rectangle(img, (p1[0], p1[1] - th - int(8 * s)), (p1[0] + tw + int(8 * s), p1[1]),
                              color, -1)
                cv2.putText(img, label, (p1[0] + int(4 * s), p1[1] - int(5 * s)),
                            cv2.FONT_HERSHEY_SIMPLEX, 0.6 * s, (20, 20, 20), max(1, int(s)))
        if w != self.WIDTH:
            img = cv2.resize(img, (self.WIDTH, int(h * self.WIDTH / w)), interpolation=cv2.INTER_AREA)
        night = illumination.is_ir(cam.camera_id)
        self._emit(cam, img, f"{people} {'person' if people == 1 else 'people'}"
                   + ("  |  NIGHT VISION" if night else ""))

    def _wall(self, cam: "VideoCamera") -> datetime | None:
        return (datetime.fromtimestamp(self.epoch.timestamp() + cam.position)
                if self.epoch is not None else None)

    def _dark(self, cam: "VideoCamera") -> None:
        """No picture now (a gap between recordings): a dark frame keeps time."""
        if cam.camera_id not in self._last:
            return                                   # not started yet
        h = self._last[cam.camera_id].shape[0] - self.TOP - self.BOTTOM
        img = np.zeros((h, self.WIDTH, 3), np.uint8)
        cv2.putText(img, "no picture (nothing recorded here)", (20, h // 2),
                    cv2.FONT_HERSHEY_SIMPLEX, 1.0, (120, 120, 120), 2)
        self._emit(cam, img, "no picture")

    def _emit(self, cam: "VideoCamera", img: np.ndarray, status: str) -> None:
        """The picture in its frame — the bar above, the panel below — written
        as many times as the clock asks (real speed)."""
        h, w = img.shape[:2]
        canvas = np.zeros((self.TOP + h + self.BOTTOM, w, 3), np.uint8)
        canvas[self.TOP:self.TOP + h] = img
        wall = self._wall(cam)
        head = (f"{cam.camera_id}  |  replay clock {wall:%H:%M:%S}" if wall else f"{cam.camera_id}") + \
            f"  |  {cam.position:7.1f} s  |  {status}  |  {_plain(cam.path.name)}"
        cv2.putText(canvas, head, (10, 27), cv2.FONT_HERSHEY_SIMPLEX, 0.6, (255, 255, 255), 1)
        y = self.TOP + h + 30
        if wall is not None:                         # what the person really did
            for lc, a, b, text in self.labels:
                if lc == cam.camera_id and a - timedelta(seconds=1) <= wall <= b + timedelta(seconds=6):
                    cv2.putText(canvas, ("LABEL  " + text)[:110], (10, y), cv2.FONT_HERSHEY_SIMPLEX,
                                0.6, (120, 255, 255), 2)
                    y += 28
        mono = time.monotonic()
        shown = [e for e in self.events if e[1] == cam.camera_id and mono - e[0] <= self.EVENT_SECS]
        for _, _, sev, text in reversed(shown[-3:]):  # what the AI raised
            if y > self.TOP + h + self.BOTTOM - 8:
                break
            (tw, th), _ = cv2.getTextSize(text[:100], cv2.FONT_HERSHEY_SIMPLEX, 0.6, 2)
            cv2.rectangle(canvas, (8, y - th - 8), (20 + tw, y + 6),
                          _SEVERITY_BGR.get(sev, _SEVERITY_BGR["info"]), -1)
            cv2.putText(canvas, "AI  " + text[:96], (12, y), cv2.FONT_HERSHEY_SIMPLEX, 0.6,
                        (255, 255, 255), 2)
            y += 30
        writer = self.writers.get(cam.camera_id)
        if writer is None:
            writer = self.writers[cam.camera_id] = cv2.VideoWriter(
                str(self.dir / f"{cam.camera_id}.mp4"), cv2.VideoWriter_fourcc(*"mp4v"),
                Annotator.FPS, (canvas.shape[1], canvas.shape[0]))
        t0 = self._t0.setdefault(cam.camera_id, mono)
        if canvas.shape != self._last.get(cam.camera_id, canvas).shape:
            canvas = cv2.resize(canvas, (self._last[cam.camera_id].shape[1],
                                         self._last[cam.camera_id].shape[0]))
        self._last[cam.camera_id] = canvas
        due = int((mono - t0) * Annotator.FPS) + 1 - self._written.get(cam.camera_id, 0)
        for _ in range(max(1, due)):
            writer.write(canvas)
        self._written[cam.camera_id] = self._written.get(cam.camera_id, 0) + max(1, due)

    def close(self) -> None:
        for writer in self.writers.values():
            writer.release()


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


def _real_rate(path: Path, declared: float, frames: float) -> tuple[float, float | None]:
    """(frames a second, seconds) a recording really has.

    A camera lowers its rate at night (the Tapo C260: 20 a second in infrared)
    while the file still declares 25; played at the declared rate an infrared
    minute ran 25 % fast — 48 s for 60 — so every hold time in the rules was a
    fifth shorter and the replay clock drifted 12 s a minute (11-29 office
    session). ffprobe counts the frames without decoding them; without it, or
    within 5 %, the declared rate stands."""
    fallback = (declared, frames / declared if frames > 0 else None)
    try:
        info = json.loads(subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0", "-count_packets",
             "-show_entries", "stream=nb_read_packets:format=duration", "-of", "json", str(path)],
            capture_output=True, text=True, timeout=30).stdout)
        n = int(info["streams"][0]["nb_read_packets"])
        secs = float(info["format"]["duration"])
    except (OSError, ValueError, KeyError, IndexError, subprocess.SubprocessError):
        return fallback
    if n <= 0 or secs <= 0:
        return fallback
    real = n / secs
    return (real if abs(real - declared) > 0.05 * declared else declared), secs


def _frame_times(path: Path) -> list[float] | None:
    """Each frame's own time in a recording, from 0, in the order shown.

    One rate cannot play a file whose rate changes inside it at true speed: a
    file joined from a camera's recordings (11-29 living room: 20 frames a
    second in infrared, 25 by day) ran its night 17 % fast and its day 6 % slow
    at the average. ffprobe lists the packets' times without decoding them;
    None without it (the file's rate is used instead)."""
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
             "packet=pts_time", "-of", "csv=p=0", str(path)],
            capture_output=True, text=True, timeout=300).stdout
        t = sorted(float(v) for v in (line.strip().strip(",") for line in out.splitlines())
                   if v and v != "N/A")
    except (OSError, ValueError, subprocess.SubprocessError):
        return None
    return [x - t[0] for x in t] if len(t) > 1 else None


def _frame_due(times: list[float] | None, fps: float, elapsed: float) -> int:
    """The frame a camera shows `elapsed` seconds into a piece: by each frame's
    own time when known, else by the file's rate."""
    if not times:
        return int(elapsed * fps)
    i = bisect.bisect_right(times, elapsed) - 1
    if i == len(times) - 1:                    # past the last listed frame: on at the rate
        i += int((elapsed - times[-1]) * fps)
    return i


class VideoCamera(threading.Thread):
    """Publishes the frame the wall clock has reached, like a camera. Its
    pieces play at their offsets on the run's shared clock (0 for a single
    video); between them it publishes nothing, like a room nobody is in. Within
    a piece each frame comes at its own recorded time (_frame_times), so a file
    whose rate changes inside it plays at true speed."""

    def __init__(self, path: Path, camera_id: str, frames: FrameBuffer,
                 mirror: bool, pieces: list[tuple[float, Path]]) -> None:
        super().__init__(daemon=True, name=f"replay-{camera_id}")
        self.path, self.camera_id, self.frames, self.mirror = path, camera_id, frames, mirror
        self.pieces = []                           # (offset s, file, fps, duration s, frame times)
        for offset, f in pieces:
            cap = cv2.VideoCapture(str(f))
            if not cap.isOpened():
                raise SystemExit(f"cannot open {f}")
            declared = cap.get(cv2.CAP_PROP_FPS) or 25.0
            n = cap.get(cv2.CAP_PROP_FRAME_COUNT) or 0
            cap.release()
            times = _frame_times(f)
            if times:
                secs = times[-1] * len(times) / (len(times) - 1)   # + one mean frame time
                fps = len(times) / secs
            else:
                fps, secs = _real_rate(f, declared, n)
            self.pieces.append((offset, f, fps, secs, times))
        self.fps = self.pieces[0][2]
        last = self.pieces[-1]
        self.duration = last[0] + last[3] if last[3] else None
        self.position = 0.0                        # seconds reached on the shared clock
        self.published = 0
        self.done = threading.Event()

    def run(self) -> None:
        t0, fid = time.monotonic(), 0
        for offset, f, fps, _, times in self.pieces:
            while time.monotonic() - t0 < offset:  # a gap: nothing recorded
                self.position = time.monotonic() - t0
                time.sleep(0.05)
            cap, index = cv2.VideoCapture(str(f)), -1
            start = t0 + offset
            while True:
                want = _frame_due(times, fps, time.monotonic() - start)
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
                    self.position = offset + (times[min(index, len(times) - 1)] if times
                                              else index / fps)
                    self.frames.update(self.camera_id, frame, fid, clock.now(), fps)
                    self.published += 1
                if ended:
                    break
                nxt = times[index + 1] if times and index + 1 < len(times) else (index + 1) / fps
                time.sleep(max(0.0, nxt - (time.monotonic() - start)))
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
    ap.add_argument("--annotate", action="store_true",
                    help="also write <out>/<camera>.mp4: what the AI saw, at 10 fps, real speed")
    ap.add_argument("--labels", default=None,
                    help="FILE:DATE — what really happened (JSON, camera clock), shown in --annotate")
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
    annot = Annotator(_OUT, _load_labels(args.labels), epoch) if args.annotate else None
    next_frame = 0.0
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
            if annot is not None:
                annot.event(e.camera_id, e.severity, row["text"])
            print(f"  [{at:6.1f}s{' ' + wall if wall else ''}] {e.camera_id} "
                  f"EVENT {e.event_type} ({e.severity}) "
                  f"track {e.track_id} — {row['text']}")
        if annot is not None and time.monotonic() >= next_frame:
            next_frame = time.monotonic() + 1.0 / Annotator.FPS
            for c in cams:
                annot.frame(c, frames, tracks, poses, postures, ctx)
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
        time.sleep(0.02 if annot is not None else 0.1)

    if annot is not None:
        annot.close()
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
    if annot is not None:
        print("videos: " + ", ".join(str(_OUT / f"{c}.mp4") for c in annot.writers))
    return 0


if __name__ == "__main__":
    code = main()
    sys.stdout.flush()
    sys.stderr.flush()
    # The report is written. Leave without the interpreter's teardown: the GPU
    # engines' native threads abort the process ("terminate called without an
    # active exception") when Python finalises around them.
    os._exit(code)
