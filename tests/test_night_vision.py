"""
Night vision — the camera switches to INFRARED and the stack must follow.

An infrared camera recognises nobody (owner, 2026-11-29): no ReID, no face, no
lock there, and everyone it sees is "a person" whose fall, no-motion and
movement go out for anyone. What this pins down, each in BOTH directions (the
night behaviour must act at night AND leave the daytime path as it was):

  1. the modality of each camera is read correctly from the picture — colour vs
     infrared, a tinted monochrome still infrared, a dead band that holds, no
     flapping — and the camera's own ONVIF IrCutFilter settles only the dead band;
  2. the ONVIF read is read-only and tells "not reported" (Tapo) from
     "unreachable";
  3. an infrared camera is never matched: a lock held at lights-out is released
     and its identities cleared, while a colour camera is evaluated as before;
  4. a fall seen on infrared is anyone's and passes the cloud's recipient gate;
     a stranger's fall in colour is still held;
  5. anyone moving on infrared is "a person", never "a visitor";
  6. a colour<->infrared switch neither fakes a movement nor advances no_motion;
  7. IR sensor noise cannot pass a smear through the crop-quality gate;
  8. one gallery (old infrared files are never read), and the tracker embeds and
     looks at faces in colour only;
  9. the night rule set holds picture values only.

Run:  PYTHONPATH=edge python tests/test_night_vision.py
"""
import sys
import tempfile
import time
import types
from pathlib import Path
from xml.etree import ElementTree

import numpy as np
import cv2

from config.settings import settings

settings.visitor_snapshot_interval_secs = 0.05      # test scale

from common import clock                                   # noqa: E402
from detection.detection_schema import BoundingBox         # noqa: E402
from ingestion import illumination                         # noqa: E402
from ingestion.illumination import Modality                # noqa: E402
from pose.posture_buffer import PostureBuffer              # noqa: E402
from reid import crop_quality                              # noqa: E402
from reid.identity_buffer import IdentityBuffer            # noqa: E402
from reid.identity_schema import Identity                  # noqa: E402
from config import scene_rules                             # noqa: E402
from rules.rule_context import RuleContext                 # noqa: E402
from rules.target_motion import TargetMotionDetector       # noqa: E402
from rules.visitor_rule import VisitorRule                 # noqa: E402
from tracking.track_buffer import TrackBuffer              # noqa: E402
from tracking.track_schema import Track, TrackResult       # noqa: E402
from tracking.track_feature_buffer import TrackFeatureBuffer  # noqa: E402


failures: list[str] = []


def check(label: str, ok: bool, detail: str = "") -> None:
    print(f"  {'ok  ' if ok else 'FAIL'}  {label}{('  — ' + detail) if detail else ''}")
    if not ok:
        failures.append(label)


RNG = np.random.default_rng(7)


# ---- synthetic pictures ----------------------------------------------------

def colour_frame() -> np.ndarray:
    """A lit room: blocks of different colours."""
    f = np.zeros((360, 640, 3), np.uint8)
    for i in range(8):
        for j in range(4):
            f[j * 90:(j + 1) * 90, i * 80:(i + 1) * 80] = RNG.integers(40, 220, 3)
    return f


def ir_frame(tint=(0, 0, 0)) -> np.ndarray:
    """What the camera streams at night: luminance only (+ an optional UNIFORM
    tint, which is a cast, not colour)."""
    g = np.zeros((360, 640), np.uint8)             # a room: things of different
    for i in range(8):                              # IR brightness, plus sensor noise
        for j in range(4):
            g[j * 90:(j + 1) * 90, i * 80:(i + 1) * 80] = RNG.integers(30, 220)
    g = cv2.GaussianBlur(g, (7, 7), 2)
    f = cv2.merge([g, g, g]).astype(np.int16) + np.array(tint, np.int16)
    f += RNG.integers(-6, 7, (360, 640, 1), dtype=np.int16)
    return np.clip(f, 0, 255).astype(np.uint8)


def band_frame(d: int = 5) -> np.ndarray:
    """Barely-coloured: chroma wobbling +-d around neutral — inside the dead
    band (the 160-px measurement averages pixel-level chroma noise down, which is
    exactly what keeps infrared sensor noise from reading as colour)."""
    y = np.zeros((360, 640), np.uint8)             # the same kind of room
    for i in range(8):
        for j in range(4):
            y[j * 90:(j + 1) * 90, i * 80:(i + 1) * 80] = RNG.integers(60, 200)
    sign = np.where(RNG.random((360, 640)) < 0.5, -1, 1)
    cr = np.clip(128 + d * sign, 0, 255).astype(np.uint8)
    cb = np.clip(128 - d * sign, 0, 255).astype(np.uint8)
    return cv2.cvtColor(cv2.merge([y, cr, cb]), cv2.COLOR_YCrCb2BGR)


# =============================================================================
print("\n1. modality is read from the picture")
illumination.reset()
c, _ = illumination.measure(colour_frame())
i, _ = illumination.measure(ir_frame())
t, _ = illumination.measure(ir_frame(tint=(18, -6, 20)))
b, _ = illumination.measure(band_frame())
check("a lit colour room measures well above the colour bar",
      c is not None and c >= settings.illumination_color_min_chroma, f"{c:.1f}")
check("an infrared frame measures ~0", i is not None
      and i <= settings.illumination_ir_max_chroma, f"{i:.2f}")
check("a UNIFORM tint on monochrome is still infrared (a cast is not colour)",
      t is not None and t <= settings.illumination_ir_max_chroma, f"{t:.2f}")
check("a barely-coloured frame lands in the dead band",
      b is not None and settings.illumination_ir_max_chroma < b
      < settings.illumination_color_min_chroma, f"{b:.2f}")
dark = np.full((360, 640, 3), 4, np.uint8)
check("a black frame cannot be judged (None, not a guess)",
      illumination.measure(dark)[0] is None)

grey = np.full((720, 1280, 3), 128, np.uint8)             # decoder concealment
check("a flat decoder-grey frame has no modality (not infrared)",
      illumination.measure(grey)[0] is None)
part = colour_frame().copy()
part[: part.shape[0] * 3 // 4] = 128                        # 3/4 concealed
check("a mostly-concealed frame has no modality either",
      illumination.measure(part)[0] is None)
illumination.reset()
illumination.observe("gcam", colour_frame())
for _ in range(settings.illumination_confirm_samples + 2):
    illumination.observe("gcam", grey)
check("a colour camera fed grey frames stays colour", not illumination.is_ir("gcam"))
illumination.reset()

print("\n2. hysteresis: decide at once, switch only on sustained evidence")
illumination.reset()
check("unknown camera reads as COLOUR (the daytime default)",
      illumination.modality("cam") is Modality.COLOR and illumination.epoch("cam") == 0)
illumination.observe("cam", colour_frame())
check("first decisive sample decides immediately",
      illumination.modality("cam") is Modality.COLOR and illumination.epoch("cam") == 1)
n = settings.illumination_confirm_samples
for _ in range(n - 1):
    illumination.observe("cam", ir_frame())
check(f"{n - 1} infrared samples are not enough to switch",
      not illumination.is_ir("cam"))
illumination.observe("cam", ir_frame())
check(f"the {n}th switches to NIGHT VISION and bumps the epoch",
      illumination.is_ir("cam") and illumination.epoch("cam") == 2)
for k in range(12):                                  # headlight / lamp flicker
    illumination.observe("cam", colour_frame() if k % 2 else ir_frame())
check("alternating evidence never flaps the mode",
      illumination.is_ir("cam") and illumination.epoch("cam") == 2)
for _ in range(n + 2):
    illumination.observe("cam", band_frame())
check("the dead band HOLDS the current mode", illumination.is_ir("cam"))
for _ in range(n):
    illumination.observe("cam", dark)
check("an unjudgeable frame is no evidence either way", illumination.is_ir("cam"))
illumination.observe("cam", ir_frame())
d = illumination.describe("cam")
check("describe() reports the mode and the evidence",
      d["night_vision"] is True and d["modality"] == "ir"
      and d["decided_by"] == "image" and d["chroma"] is not None)

print("\n3. the camera's ONVIF IrCutFilter settles ONLY the dead band")
illumination.reset()
illumination.observe("c2", colour_frame())
illumination.set_onvif_ir_cut("c2", "OFF")           # camera: filter out = IR
for _ in range(n):
    illumination.observe("c2", band_frame())
check("dead band + camera says OFF -> infrared, decided by the camera",
      illumination.is_ir("c2") and illumination.state("c2").decided_by == "camera")
illumination.set_onvif_ir_cut("c2", "OFF")
for _ in range(n):
    illumination.observe("c2", colour_frame())
check("a decisively COLOUR picture overrides the camera's claim",
      not illumination.is_ir("c2"))
illumination.set_onvif_ir_cut("c2", "AUTO")
for _ in range(n + 2):
    illumination.observe("c2", band_frame())
check("AUTO states nothing about now: dead band holds",
      not illumination.is_ir("c2"))
illumination.reset()


# =============================================================================
print("\n4. ONVIF read: IrCutFilter, read-only, 'not reported' vs 'unreachable'")
import onvif.client as oc                                  # noqa: E402
from onvif.soap import OnvifError                          # noqa: E402

_real_call = oc.call
sent: list[str] = []


def fake_call(mode, *, fault=False, down=False):
    def call(url, body, user="", pw="", timeout=6.0):
        sent.append(body)
        if down:
            raise OnvifError("cannot reach camera")
        if "GetServices" in body or "GetCapabilities" in body:
            raise OnvifError("SOAP fault: not supported")   # Tapo does this
        if "GetVideoSources" in body:
            return ElementTree.fromstring(
                "<Body><GetVideoSourcesResponse><VideoSources token='vs1'/>"
                "</GetVideoSourcesResponse></Body>")
        if "GetImagingSettings" in body:
            if fault:
                raise OnvifError("SOAP fault: ActionNotSupported")
            ir = f"<IrCutFilter>{mode}</IrCutFilter>" if mode else ""
            return ElementTree.fromstring(
                "<Body><GetImagingSettingsResponse><ImagingSettings>"
                f"<Brightness>50</Brightness>{ir}"
                "</ImagingSettings></GetImagingSettingsResponse></Body>")
        raise AssertionError(body)
    return call


try:
    oc.call = fake_call("AUTO")
    check("a camera reporting IrCutFilter AUTO -> 'AUTO'",
          oc.OnvifCamera("http://x/onvif/service", "u", "p").ir_cut_filter() == "AUTO")
    oc.call = fake_call("OFF")
    check("... OFF -> 'OFF'",
          oc.OnvifCamera("http://x", "u", "p").ir_cut_filter() == "OFF")
    oc.call = fake_call(None)
    check("Tapo-shaped settings (no IrCutFilter) -> None, not an error",
          oc.OnvifCamera("http://x", "u", "p").ir_cut_filter() is None)
    oc.call = fake_call("ON", fault=True)
    check("imaging not offered (SOAP fault) -> None",
          oc.OnvifCamera("http://x", "u", "p").ir_cut_filter() is None)
    oc.call = fake_call("ON", down=True)
    try:
        oc.OnvifCamera("http://x", "u", "p").ir_cut_filter()
        check("an unreachable camera raises (so it is asked again)", False)
    except OnvifError:
        check("an unreachable camera raises (so it is asked again)", True)
    check("nothing ever WRITES to the camera",
          sent and not any(b.lstrip().startswith("<Set") for b in sent))
finally:
    oc.call = _real_call


# =============================================================================
print("\n5. an infrared camera recognises nobody: no lock, no identity, no match")
illumination.reset()
for _ in range(settings.illumination_confirm_samples + 1):
    illumination.observe("LIVING", ir_frame())
illumination.observe("LOUNGE", colour_frame())


class _SpyManager:
    """Records which cameras the lock manager was asked about."""
    def __init__(self):
        self.asked: list[str] = []

    def update(self, camera_id, boxes, feat_for, face_for=None, elsewhere=frozenset()):
        self.asked.append(camera_id)
        from reid.target_lock import LockOutcome
        return LockOutcome()

    def forget(self, camera_id):
        self.asked.append(f"forget:{camera_id}")


def _person(cam: str, tid: int, k: int) -> TrackResult:
    now = clock.now()
    return TrackResult(camera_id=cam, frame_id=k, timestamp=now, tracks=[
        Track(track_id=tid, camera_id=cam, frame_id=k, timestamp=now,
              bbox=BoundingBox(x1=100.0, y1=100.0, x2=190.0, y2=400.0),
              confidence=0.9)])


with tempfile.TemporaryDirectory() as tmp:
    old_dir, settings.data_dir = settings.data_dir, tmp
    try:
        from reid.reid_runner import ReIDRunner                 # noqa: E402
        from reid.target_registry import TargetRegistry         # noqa: E402
        tracks_rr, idents_rr, reg = TrackBuffer(), IdentityBuffer(), TargetRegistry()
        rr = ReIDRunner(tracks_rr, TrackFeatureBuffer(), idents_rr,
                        types.SimpleNamespace(size=1, recipient_ids=lambda: ["ravi"]),
                        target_registry=reg)
        spy = rr._manager = _SpyManager()
        # The recipient was locked on the living-room camera in daylight.
        reg.lock("LIVING", 3, "ravi")
        idents_rr.update(Identity(track_id=3, camera_id="LIVING", frame_id=1,
                                  timestamp=clock.now(), recipient_id="ravi",
                                  is_target=True, confidence=0.9))
        tracks_rr.update(_person("LIVING", 3, 2))
        tracks_rr.update(_person("LOUNGE", 5, 2))
        rr._tick()
        check("the lock manager is never asked about an infrared camera",
              "LIVING" not in spy.asked and "forget:LIVING" in spy.asked, str(spy.asked))
        check("... while a colour camera is evaluated as before", "LOUNGE" in spy.asked)
        check("a lock held when the lights went out is released",
              reg.get("LIVING") is None)
        check("... and the camera's identities are cleared (nobody is the target)",
              not idents_rr.get_all().get("LIVING"))
    finally:
        settings.data_dir = old_dir


# =============================================================================
print("\n6. on infrared a fall is anyone's: it carries no recipient and goes out")
from pose.posture_buffer import PostureRecord               # noqa: E402
from pose.posture_classifier import Posture                 # noqa: E402
from rules.fall_rule import FallRule                        # noqa: E402


def _fall_event(cam: str, target: bool):
    postures, idents = PostureBuffer(), IdentityBuffer()
    now = clock.now()
    postures.update(PostureRecord(camera_id=cam, track_id=9, posture=Posture.FALLEN,
                                  confidence=0.9, timestamp=now,
                                  torso_angle_deg=85.0, knee_angle_deg=170.0))
    if target:
        idents.update(Identity(track_id=9, camera_id=cam, frame_id=1, timestamp=now,
                               recipient_id="ravi", is_target=True, confidence=0.9))
    ctx = RuleContext(frames=None, detections=None, tracks=TrackBuffer(), poses=None,
                      postures=postures, identities=idents,
                      posture_tracker=types.SimpleNamespace(
                          confirm_fall=lambda c, t: True))
    return FallRule().evaluate(ctx)[0]


e = _fall_event("LIVING", target=False)
check("infrared: the fall is anyone's (Event.anyone) with no recipient id",
      e.anyone and e.recipient_id is None)
e = _fall_event("LOUNGE", target=True)
check("colour: the recipient's fall carries their id, as before",
      not e.anyone and e.recipient_id == "ravi")
e = _fall_event("LOUNGE", target=False)
check("colour: a stranger's fall is not anyone's (the recipient gate applies)",
      not e.anyone and e.recipient_id is None)

from alerts.cloud_alert_publisher import held_by_recipient_gate  # noqa: E402
check("the cloud gate lets an infrared fall through",
      not held_by_recipient_gate(_fall_event("LIVING", target=False)))
check("... and still holds a stranger's fall seen in colour",
      held_by_recipient_gate(_fall_event("LOUNGE", target=False)))
check("... and passes the recipient's own fall",
      not held_by_recipient_gate(_fall_event("LOUNGE", target=True)))


# =============================================================================
print("\n7. on infrared anyone moving is 'a person', never 'a visitor'")
illumination.reset()


def _vworld():
    tracks, idents, postures = TrackBuffer(), IdentityBuffer(), PostureBuffer()
    ctx = RuleContext(frames=None, detections=None, tracks=tracks, poses=None,
                      postures=postures, posture_tracker=None, identities=idents)
    return ctx, tracks, idents


def _walk(bufs, cam, step, target_cam=None):
    ctx, tracks, idents = bufs
    now = clock.now()
    tracks.update(TrackResult(camera_id=cam, frame_id=step, timestamp=now, tracks=[
        Track(track_id=7, camera_id=cam, frame_id=step, timestamp=now,
              bbox=BoundingBox(x1=100.0 + step * 30, y1=100.0,
                               x2=190.0 + step * 30, y2=400.0), confidence=0.9)]))
    if target_cam:
        tracks.update(TrackResult(camera_id=target_cam, frame_id=step,
                                  timestamp=now, tracks=[
            Track(track_id=1, camera_id=target_cam, frame_id=step, timestamp=now,
                  bbox=BoundingBox(x1=10.0, y1=10.0, x2=100.0, y2=300.0),
                  confidence=0.9)]))
        idents.update(Identity(track_id=1, camera_id=target_cam, frame_id=step,
                               timestamp=now, recipient_id="ravi", is_target=True,
                               confidence=0.9))


def _moving_events(cam_ir: bool, target_cam=None) -> list:
    illumination.reset()
    for _ in range(settings.illumination_confirm_samples + 1):
        illumination.observe("hall", ir_frame() if cam_ir else colour_frame())
    rule, bufs, out = VisitorRule(), _vworld(), []
    for step in range(8):
        _walk(bufs, "hall", step, target_cam)
        out += rule.evaluate(bufs[0])
        time.sleep(0.02)
    return out


ev = _moving_events(False)
check("colour camera: a walking stranger is a visitor, as before",
      ev and all(e.event_type == "visitor_motion_snapshot" and not e.anyone for e in ev))
ev = _moving_events(True)
check("infrared camera, recipient nowhere: a 'person moving' snapshot, for anyone",
      ev and all(e.event_type == "person_motion_snapshot" and e.anyone for e in ev))
ev = _moving_events(True, target_cam="bedroom")
check("infrared camera, recipient seen elsewhere: still a person, never a visitor",
      ev and all(e.event_type == "person_motion_snapshot" for e in ev))

from events.event_enricher import EventEnricher, NON_RECIPIENT_TYPES  # noqa: E402
check("'person moving' needs no recipient at the cloud gate",
      "person_motion_snapshot" in NON_RECIPIENT_TYPES
      and "person_motion_snapshot" in settings.cloud_snapshot_event_types)
bufs = _vworld()
now = clock.now()
bufs[1].update(TrackResult(camera_id="hall", frame_id=1, timestamp=now, tracks=[
    Track(track_id=t, camera_id="hall", frame_id=1, timestamp=now,
          bbox=BoundingBox(x1=100.0 * t, y1=100.0, x2=100.0 * t + 80, y2=400.0),
          confidence=0.9) for t in (1, 2, 3)]))
enr = EventEnricher.__new__(EventEnricher)
mk = types.SimpleNamespace
check("infrared text: the others are people — never 'the care recipient'",
      enr._co_present(mk(camera_id="hall", track_id=1, anyone=True), bufs[0])
      == "with 2 other people")
check("... one other: 'with another person'",
      enr._co_present(mk(camera_id="hall", track_id=1, anyone=True),
                      mk(fresh_tracks=lambda _now: {"hall": mk(tracks=[
                          mk(track_id=1), mk(track_id=2)])},
                         tracks=True, identities=True))
      == "with another person")
check("colour text unchanged: unknown others are visitors",
      enr._co_present(mk(camera_id="hall", track_id=1, anyone=False), bufs[0])
      == "with 2 visitors")
illumination.reset()


# =============================================================================
print("\n8. a colour<->infrared switch neither fakes movement nor advances no_motion")


class _Box:
    x1, y1, x2, y2 = 200.0, 100.0, 300.0, 340.0
    width, height = 100.0, 240.0


day_scene = colour_frame()
night_scene = ir_frame()
det = TargetMotionDetector()
t0 = clock.now()
from datetime import timedelta                              # noqa: E402
k = 0


def step(frame, epoch):
    global k
    k += 1
    noisy = np.clip(frame.astype(np.int16) + RNG.integers(-2, 3, frame.shape),
                    0, 255).astype(np.uint8)
    return det.update("cam", None, _Box(), noisy, t0 + timedelta(seconds=k),
                      scene_epoch=epoch)


for _ in range(settings.pixel_noise_min_samples + 10):
    v = step(day_scene, 1)
still_before = v.still_secs
check("daylight: still, accruing", not v.moving and still_before > 5, f"{still_before}")
v = step(night_scene, 2)                                     # IR-cut clicks
check("the switch is NOT a movement", not v.moving, v.reason)
check("... and the clock is HELD, not reset", v.still_secs == still_before,
      f"{v.still_secs} vs {still_before}")
held = [step(night_scene, 2) for _ in range(settings.pixel_noise_min_samples - 2)]
check("while re-learning the night scene: held, never moving",
      all((not h.moving) and h.still_secs == still_before for h in held))
for _ in range(6):
    v = step(night_scene, 2)
check("re-learned: accruing again from where it was held",
      not v.moving and v.still_secs > still_before, f"{v.still_secs}")

det2 = TargetMotionDetector()
k = 0
for _ in range(settings.pixel_noise_min_samples + 10):
    det2.update("cam", None, _Box(), day_scene, t0 + timedelta(seconds=k))
    k += 1
ctl = [det2.update("cam", None, _Box(), night_scene, t0 + timedelta(seconds=k + j))
       for j in range(1, 4)]
check("(control) without the epoch the same switch reads as a MOVEMENT "
      "and restarts the clock", any(c.moving for c in ctl),
      ", ".join(c.reason for c in ctl))


# =============================================================================
print("\n9. infrared sensor noise cannot pass a smear through the crop gate")


class _B:
    x1, y1, x2, y2 = 100.0, 100.0, 196.0, 340.0


smear = cv2.GaussianBlur(cv2.merge([np.full((240, 96), 128, np.uint8)] * 3),
                         (9, 9), 3)
smear = np.clip(smear.astype(np.float32)
                + RNG.normal(0, 6, smear.shape[:2])[..., None], 0, 255).astype(np.uint8)
body = np.full((240, 96), 90, np.uint8)
body[:, ::12] = 200
body[::20, :] = 40
body = cv2.merge([body] * 3)
day_q = crop_quality.assess(smear, _B(), 1920, 1080, 0.9)
ir_q = crop_quality.assess(smear, _B(), 1920, 1080, 0.9, ir=True)
check("(the flaw) the daytime gate calls a noisy smear sharp", day_q.ok,
      f"lap {day_q.sharpness:.0f}")
check("the IR gate rejects the same smear", not ir_q.ok, ir_q.reason)
check("the IR gate passes a genuinely sharp body",
      crop_quality.assess(body, _B(), 1920, 1080, 0.9, ir=True).ok)
check("the daytime reason text is unchanged",
      crop_quality.assess(np.full((240, 96, 3), 128, np.uint8), _B(), 1920,
                          1080).reason.startswith("too blurred (lap var"))


# =============================================================================
print("\n10. one gallery: the infrared stores an older version left are never read")
from enrollment import enrollment_manager as em_mod         # noqa: E402


def unit(i: int) -> np.ndarray:
    v = np.zeros(settings.reid_embedding_dim, np.float32)
    v[i] = 1.0
    return v


with tempfile.TemporaryDirectory() as tmp:
    old = settings.data_dir
    settings.data_dir = tmp
    try:
        mgr = em_mod.EnrollmentManager()
        mgr.save_embeddings("ravi", np.stack([unit(0), unit(1)]))
        body_dir = Path(tmp) / "recipients" / "ravi" / "body"
        np.save(body_dir / "embeddings_ir.npy", np.stack([unit(2)]))   # old night files
        np.save(body_dir / "adaptive_ir.npy", np.stack([unit(3)]))
        added = mgr.append_adaptive("ravi", unit(4), "", cap=10, dedup_cos=0.92)
        emb, ids, labels = mgr.load_gallery()
        check("the gallery holds the enrolled and learned looks only",
              emb.shape[0] == 3 and ids == ["ravi"] * 3 and added, str(emb.shape))
        check("... never an infrared look", not any(float(r @ unit(2)) > 0.5
                                                     or float(r @ unit(3)) > 0.5
                                                     for r in emb))
        st = mgr.embedding_stats("ravi")
        check("stats report one gallery", st["enrolled"] == 2 and st["adaptive"] == 1
              and "enrolled_ir" not in st and "adaptive_ir" not in st)
    finally:
        settings.data_dir = old

from tracking.botsort import BoTSORT                        # noqa: E402

bt = BoTSORT(track_high_thresh=0.5, track_low_thresh=0.1, new_track_thresh=0.6,
             match_thresh=0.8, proximity_thresh=0.5,
             appearance_thresh=0.25, with_reid=True, lost_secs=2.0)
xywh = np.array([[150.0, 250.0, 90.0, 300.0]], np.float32)
for _ in range(3):
    tracks = bt.update(xywh, np.array([0.9], np.float32), np.stack([unit(0)]))
tid = tracks[0].track_id
bt.reset_appearance()
check("reset_appearance forgets the look but keeps the track",
      bt.tracked_stracks and bt.tracked_stracks[0].smooth_feat is None
      and bt.tracked_stracks[0].track_id == tid)
tracks = bt.update(xywh, np.array([0.9], np.float32), None)
check("... and on infrared (no look at all) the track carries on by motion",
      tracks and tracks[0].track_id == tid and tracks[0].smooth_feat is None)

from detection.detection_buffer import DetectionBuffer      # noqa: E402
from tracking.tracking_runner import TrackingRunner         # noqa: E402

illumination.reset()
fb = TrackFeatureBuffer()
tr = TrackingRunner(DetectionBuffer(), TrackBuffer(), feature_buffer=fb)
illumination.observe("cam", colour_frame())
check("tracker: colour camera -> not IR", tr._follow_light("cam") is False)
fb.update("cam", 1, unit(0), unit(0), 1, clock.now())
for _ in range(settings.illumination_confirm_samples):
    illumination.observe("cam", ir_frame())
check("tracker: after the switch -> IR", tr._follow_light("cam") is True)
check("... and the colour-era feature records are dropped", fb.get("cam", 1) is None)
tr._with_reid, tr._extractor, tr._frames = True, object(), object()
check("tracker: nothing is embedded on infrared",
      tr._maybe_embed("cam", [object()], ir=True) is None)
tr._face_gallery = types.SimpleNamespace(size=1)
tr._gallery = object()
tr._maybe_face("cam", [object()], True)
check("tracker: no face is looked at on infrared", "cam" not in tr._last_face)
illumination.reset()


# =============================================================================
print("\n11. the night rule set holds picture values only, no identity")
check("identity values are the same everywhere (the night set inherits them)",
      scene_rules.NIGHT.reid_match_threshold == settings.reid_match_threshold
      == scene_rules.DAY.reid_match_threshold)
check("no night identity setting is left",
      not [k for k in type(settings).model_fields
           if k.startswith("night_") and not k.startswith("night_crop_")])
check("the infrared crop gate: on at night, off by day",
      scene_rules.NIGHT.crop_sharpness_denoise
      and not scene_rules.DAY.crop_sharpness_denoise
      and scene_rules.NIGHT.crop_min_sharpness == settings.night_crop_min_sharpness)
illumination.observe("cam9", ir_frame())
check("an infrared camera runs the night set, an unknown one the day set",
      scene_rules.for_camera("cam9") is scene_rules.NIGHT
      and scene_rules.for_camera("nobody") is scene_rules.DAY)
illumination.reset()

print()
if failures:
    print(f"{len(failures)} night-vision check(s) FAILED:")
    for f in failures:
        print(f"  - {f}")
    sys.exit(1)
print("All night-vision checks passed.")
