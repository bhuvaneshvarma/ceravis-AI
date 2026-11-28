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


def zone(name, x1, y1, x2, y2):
    return {"camera_id": "c", "zone_name": name,
            "polygon": [[x1, y1], [x2, y1], [x2, y2], [x1, y2]]}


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
    check(f"{order}: feet in the TV zone are dropped, and it names nothing",
          r.is_excluded("c", 700, 200) and r.area_for("c", 700, 200) == "Bedroom floor")
desk = ZoneResolver(_Zones([zone("Monitoring desk", 0, 0, 100, 100)]))
check("a 'Monitoring desk' keeps its people (no substring match)",
      not desk.is_excluded("c", 50, 50) and desk.area_for("c", 50, 50) == "Monitoring desk")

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

out = zone_name_roles(name=["TV wall", "Bed", "Kitchen"])
check("each name's role", [z["role"] for z in out["zones"]] == ["ignored", "rest", "area"])
check("every role with its words",
      [r["role"] for r in out["roles"]] == ["ignored", "floor", "rest", "area"]
      and "tv" in out["roles"][0]["words"] and "bed" in out["roles"][2]["words"]
      and "chair" not in out["roles"][2]["words"])

if failures:
    print(f"\n{len(failures)} FAILED: " + "; ".join(failures))
    sys.exit(1)
print("\nAll zone-role checks passed.")
