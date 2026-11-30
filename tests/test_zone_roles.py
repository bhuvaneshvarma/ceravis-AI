"""
What a zone's name means (common/zone_roles.py) — the one reader, and every
place that asks it.

  1. Roles from whole words, in order: ignored, floor, rest place, area. A
     substring is not a word ("Monitoring desk" is not a monitor, "bedside" is
     not a bed); a plural is ("TVs", "couches"). "chair", "bench" and "lounge"
     are not rest places.
  2. The resolver: an ignored zone drops the person and is never named; the
     place named is the zone they are on before the floor around it, whatever
     the drawing order; a rest place counts wherever it overlaps.
  3. The floor reference reads floors and furniture the same way.
  4. The fall on a bed drawn over the floor is lying down (at bed height),
     drawn in either order.
  5. The zones page's /roles answer.
  6. The installer's choice decides: "ignore" always ignores, "watch" never
     does whatever the name; a zone saved before the choice is read from its
     name as before; a name with an ignore word only suggests it.
  7. An ignored zone drops a box drawn inside it (a reflection, a figure on a
     screen) and keeps a person standing in front of it: larger than the
     zone, or reaching below it; any zone shape.

Run:  PYTHONPATH=edge python tests/test_zone_roles.py
"""
import sys
from types import SimpleNamespace

from common import zone_roles
from common.floor_reference import FloorReference
from common.zone_resolver import ZoneResolver

failures: list[str] = []


def check(label: str, ok: bool, detail: str = "") -> None:
    print(f"  {'ok  ' if ok else 'FAIL'}  {label}{('  — ' + detail) if detail else ''}")
    if not ok:
        failures.append(label)


class _Zones:
    def __init__(self, zones): self._z = zones
    def get_for_camera(self, cam): return [z for z in self._z if z["camera_id"] == cam]


def zone(name, x1, y1, x2, y2, ignored=None):
    z = {"camera_id": "c", "zone_name": name,
         "polygon": [[x1, y1], [x2, y1], [x2, y2], [x1, y2]]}
    if ignored is not None:
        z["ignored"] = ignored
    return z


print("1. roles from whole words")
for name, want in [
        ("TV wall", "ignored"), ("TVs", "ignored"), ("Mirror", "ignored"),
        ("Ignore - poster", "ignored"), ("Monitoring desk", "area"),
        ("Living room floor", "floor"), ("Bedside floor", "floor"),
        ("Sofa floor", "floor"), ("Floorlamp", "area"),
        ("Bed", "rest"), ("Beds", "rest"), ("Couches", "rest"), ("sofa", "rest"),
        ("Recliner", "rest"), ("Bedside", "area"), ("Sofabed", "area"),
        ("Chair", "area"), ("Bench", "area"), ("Lounge", "area"),
        ("Kitchen", "area"), ("", "area")]:
    got = zone_roles.role(name)
    check(f"{name!r} -> {want}", got == want, got)
check("a bed is a height reference", zone_roles.is_furniture("Bed"))
check("a TV table is ignored, never a height reference",
      zone_roles.role("TV table") == "ignored" and not zone_roles.is_furniture("TV table"))
d = zone_roles.describe("TV wall")
check("an ignored zone is named in no text", d["named_in_texts"] is False and d["label"] == "Ignored")
check("any other zone is named", zone_roles.describe("Fridge")["named_in_texts"] is True)

print("\n2. the resolver")
floor, bed = zone("Bedroom floor", 0, 0, 1000, 1000), zone("Bed", 100, 100, 400, 400)
tv = zone("TV", 600, 100, 800, 300)
for order, zones in (("floor first", [floor, bed, tv]), ("bed first", [bed, floor, tv])):
    r = ZoneResolver(_Zones(zones))
    check(f"{order}: on the bed is named 'Bed'", r.area_for("c", 200, 200) == "Bed")
    check(f"{order}: beside it is the floor", r.area_for("c", 500, 600) == "Bedroom floor")
    check(f"{order}: the bed is a rest place, the floor is not",
          r.is_rest("c", 200, 200) and not r.is_rest("c", 500, 600))
    check(f"{order}: a figure inside the TV zone is dropped, and it names nothing",
          r.excludes("c", 650, 150, 750, 290) and r.area_for("c", 700, 200) == "Bedroom floor")
desk = ZoneResolver(_Zones([zone("Monitoring desk", 0, 0, 100, 100)]))
check("a 'Monitoring desk' keeps its people (no substring match)",
      not desk.excludes("c", 20, 10, 80, 90) and desk.area_for("c", 50, 50) == "Monitoring desk")

print("\n3. the floor reference")
ref = FloorReference(_Zones([zone("Kitchen floor", 0, 500, 1000, 1000),
                             zone("Floorlamp", 0, 0, 100, 100),
                             zone("Table", 300, 200, 500, 400),
                             zone("TV table", 700, 200, 900, 400)]))
fl, furn = ref._polys("c")
check("one floor ('Kitchen floor'; 'Floorlamp' is not one)", len(fl) == 1)
check("one height reference ('Table'; the ignored 'TV table' is not one)", len(furn) == 1)
check("a head inside the floor is near it", ref.near_floor("c", 50, 700) is True)

print("\n4. a fall on a bed drawn over the floor")
from common import clock                        # noqa: E402
from events.event_enricher import EventEnricher  # noqa: E402
from schemas.event import Event                  # noqa: E402

track = SimpleNamespace(track_id=7, bbox=SimpleNamespace(x1=150, y1=100, x2=250, y2=300))
ctx = SimpleNamespace(
    tracks=SimpleNamespace(get=lambda cam: SimpleNamespace(tracks=[track])),
    frames=SimpleNamespace(get=lambda cam: None),
    fresh_tracks=lambda now: {}, is_person=lambda cam, t: True)
for order, zones in (("floor first", [floor, bed]), ("bed first", [bed, floor])):
    enricher = EventEnricher(camera_config=SimpleNamespace(get_by_id=lambda cam: None),
                             zone_resolver=ZoneResolver(_Zones(zones)))
    ev = enricher.enrich(Event(event_id="e", event_type="fall", camera_id="c",
                               room_name="Bedroom", timestamp=clock.now().isoformat(),
                               track_id=7, below_standing=0.6), ctx)
    check(f"{order}: lying on the bed at bed height -> Lying down in Bed",
          (ev.event_type, ev.zone_name) == ("lying_down", "Bed"),
          f"{ev.event_type} / {ev.zone_name}")

print("\n5. the zones page's answer")
from api.zone_routes import zone_name_roles      # noqa: E402

out = zone_name_roles(name=["TV wall", "Bed", "Kitchen"], ignored=[])
check("each name's role", [z["role"] for z in out["zones"]] == ["ignored", "rest", "area"])
out = zone_name_roles(name=["TV wall", "Kitchen", "Bed"], ignored=["false", "true", ""])
check("each name's role with the installer's choice, in order",
      [z["role"] for z in out["zones"]] == ["area", "ignored", "rest"]
      and [z["ignored"] for z in out["zones"]] == [False, True, None])
check("the page is told which names suggest ignoring",
      [z["suggest_ignore"] for z in out["zones"]] == [True, False, False])
check("the ignore words are marked as suggestions, the choice is the installer's",
      out["roles"][0]["chosen"] is True and not any(r["chosen"] for r in out["roles"][1:]))
check("every role with its words",
      [r["role"] for r in out["roles"]] == ["ignored", "floor", "rest", "area"]
      and "tv" in out["roles"][0]["words"] and "bed" in out["roles"][2]["words"]
      and "chair" not in out["roles"][2]["words"])

print("\n6. the installer's choice decides")
for name, ignored, want in [
        ("Kitchen", True, "ignored"), ("Bed", True, "ignored"),
        ("TV wall", False, "area"), ("Mirror", False, "area"),
        ("TV floor", False, "floor"), ("Sofa by the TV", False, "rest"),
        ("TV wall", None, "ignored"), ("Kitchen", None, "area")]:
    got = zone_roles.role(name, ignored)
    check(f"{name!r} marked {ignored} -> {want}", got == want, got)
check("a watched 'TV table' is a height reference again",
      zone_roles.is_furniture("TV table", False) and not zone_roles.is_furniture("TV table"))
check("an ignored 'Bed' is no height reference", not zone_roles.is_furniture("Bed", True))
check("a non-bool choice from a hand-edited file counts as not chosen",
      zone_roles.role("TV wall", "no") == "ignored" and zone_roles.role("Kitchen", 1) == "area")
mixed = ZoneResolver(_Zones([zone("Bedroom floor", 0, 0, 1000, 1000),
                             zone("TV", 600, 100, 800, 300, ignored=False),
                             zone("Wardrobe mirror", 100, 100, 300, 300, ignored=True),
                             zone("Old TV", 400, 600, 500, 700)]))
check("a TV zone marked 'watch' keeps its people and is named",
      not mixed.excludes("c", 650, 150, 750, 290) and mixed.area_for("c", 700, 200) == "TV")
check("a zone marked 'ignore' drops its people and names nothing",
      mixed.excludes("c", 150, 150, 250, 290) and mixed.area_for("c", 200, 200) == "Bedroom floor")
check("a zone saved before the choice is read from its name, as before",
      mixed.excludes("c", 410, 610, 490, 690))
ref = FloorReference(_Zones([zone("Floor", 0, 500, 1000, 1000, ignored=True),
                             zone("TV table", 300, 200, 500, 400, ignored=False)]))
fl, furn = ref._polys("c")
check("the floor reference follows the choice (ignored floor: none; watched TV table: one)",
      len(fl) == 0 and len(furn) == 1)

from schemas.zone import Zone                    # noqa: E402
check("a zone without the choice still loads (saved before it existed)",
      Zone(zone_id="z", camera_id="c", zone_name="Bed", polygon=[[0, 0], [1, 0], [1, 1]]).ignored is None)
check("the choice is stored with the zone",
      Zone(zone_id="z", camera_id="c", zone_name="TV", polygon=[[0, 0], [1, 0], [1, 1]],
           ignored=True).model_dump()["ignored"] is True)

print("\n7. an ignored zone drops a figure inside it, keeps a person in front of it")
from common.zone_resolver import _overlap          # noqa: E402
from config.settings import settings               # noqa: E402

check("overlap area of a square and a box", _overlap([[0, 0], [10, 0], [10, 10], [0, 10]],
                                                     5, 5, 15, 15) == 25.0)
mirror = ZoneResolver(_Zones([zone("Wardrobe mirror", 100, 100, 300, 500, ignored=True)]))
for label, box, want in [
        ("the reflection, drawn inside the mirror", (140, 150, 260, 480), True),
        ("a box 97% inside (not whole)", (110, 110, 290, 510), False),
        ("a box only 90% inside (the bar is the whole box)", (120, 140, 300, 520), False),
        ("a person in front, larger than the mirror", (90, 120, 320, 620), False),
        ("a person in front, feet on the floor below the mirror", (120, 250, 280, 600), False),
        ("a person beside it, half over its edge", (250, 150, 400, 450), False),
        ("a person elsewhere in the room", (500, 200, 600, 500), False),
        ("an empty box", (150, 150, 150, 300), False)]:
    check(f"mirror: {label} -> {'dropped' if want else 'kept'}",
          mirror.excludes("c", *box) is want)
ell = {"camera_id": "c", "zone_name": "Poster", "ignored": True,      # an L-shaped zone
       "polygon": [[0, 0], [400, 0], [400, 100], [100, 100], [100, 400], [0, 400]]}
lres = ZoneResolver(_Zones([ell]))
check("L-shaped zone: a figure in its arm is dropped", lres.excludes("c", 10, 150, 90, 380))
check("L-shaped zone: a person in its notch (outside it) is kept",
      not lres.excludes("c", 150, 150, 380, 380))
watched = ZoneResolver(_Zones([zone("Wardrobe mirror", 100, 100, 300, 500, ignored=False)]))
check("a mirror marked Watch drops nothing", not watched.excludes("c", 140, 150, 260, 480))
check("the bar is a setting (the WHOLE box)", settings.ignore_zone_min_inside == 1.0)
near = ZoneResolver(_Zones([zone("Wall mirror", 400, 100, 600, 400, ignored=True)]))
check("a person near the camera, in front of the mirror and covering it, is kept",
      not near.excludes("c", 250, 50, 750, 900))

if failures:
    print(f"\n{len(failures)} FAILED: " + "; ".join(failures))
    sys.exit(1)
print("\nAll zone-role checks passed.")
