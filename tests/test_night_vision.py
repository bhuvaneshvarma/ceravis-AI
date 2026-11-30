"""
Night vision — the camera switches to INFRARED and the stack must follow.

What this pins down, each in BOTH directions (the night rule must act at night
AND leave the daytime path exactly as it was):

  1. the modality of each camera is read correctly from the picture — colour vs
     infrared, a tinted monochrome still infrared, a dead band that holds, no
     flapping — and the camera's own ONVIF IrCutFilter settles only the dead band;
  2. the ONVIF read is read-only and tells "not reported" (Tapo) from
     "unreachable";
  3. a colour<->infrared switch neither fakes a movement nor advances no_motion;
  4. the two rule sets: an infrared camera runs the night set, everything the
     night set does not override is inherited from the day set.

Nobody is recognised in 2.0, so night vision is about the picture and the
rules alone (the identity-era night checks stay on dev_ceravis1.1).

Run:  PYTHONPATH=edge python tests/test_night_vision.py
"""
import sys
import types
from xml.etree import ElementTree

import numpy as np
import cv2

from config.settings import settings

from common import clock                                   # noqa: E402
from config import scene_rules                             # noqa: E402
from ingestion import illumination                         # noqa: E402
from ingestion.illumination import Modality                # noqa: E402
from rules.person_motion import PersonMotionDetector       # noqa: E402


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



print("\n5. a colour<->infrared switch neither fakes movement nor advances no_motion")


class _Box:
    x1, y1, x2, y2 = 200.0, 100.0, 300.0, 340.0
    width, height = 100.0, 240.0


day_scene = colour_frame()
night_scene = ir_frame()
det = PersonMotionDetector()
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

det2 = PersonMotionDetector()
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
print("\n6. two complete rule sets: an infrared camera runs the night set")
check("a rule with no night twin is inherited by the night set",
      scene_rules.NIGHT.stillness_window_secs == settings.stillness_window_secs
      == scene_rules.DAY.stillness_window_secs)
illumination.observe("cam9", ir_frame())
check("an infrared camera runs the night set, an unknown one the day set",
      scene_rules.for_camera("cam9") is scene_rules.NIGHT
      and scene_rules.for_camera("nobody") is scene_rules.DAY)
illumination.reset()

print("\n7. the person bar is the scene's: an infrared camera can run a lower one")
from types import SimpleNamespace as _NS                                  # noqa: E402
from detection.detection_runner import DetectionRunner                    # noqa: E402

runner = DetectionRunner.__new__(DetectionRunner)
runner._zones = _NS(excludes=lambda *a: False)                            # no zones drawn
weak = lambda cam: _NS(camera_id=cam, detections=[                         # noqa: E731
    _NS(confidence=0.35, bbox=_NS(x1=0, y1=0, x2=10, y2=10)),
    _NS(confidence=0.80, bbox=_NS(x1=0, y1=0, x2=10, y2=10))])
old = settings.night_detection_confidence_threshold
settings.night_detection_confidence_threshold = 0.30
illumination.observe("cam9", ir_frame())
check("night bar 0.30: a 0.35 person is kept on the infrared camera",
      len(runner._drop_excluded(weak("cam9")).detections) == 2)
check("...and dropped on a colour camera (the day bar, 0.45)",
      len(runner._drop_excluded(weak("lit")).detections) == 1)
settings.night_detection_confidence_threshold = old
check("by default the night bar is the day's", len(runner._drop_excluded(weak("cam9")).detections) == 1)
illumination.reset()

print()
if failures:
    print(f"{len(failures)} night-vision check(s) FAILED:")
    for f in failures:
        print(f"  - {f}")
    sys.exit(1)
print("All night-vision checks passed.")
