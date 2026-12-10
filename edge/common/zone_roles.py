from __future__ import annotations

"""
What a zone means to the analytics — the one place that decides it.

A zone is a polygon drawn on a camera and named by the installer, who also
chooses on the zones page whether people in it are WATCHED or the area is
IGNORED (Zone.ignored). It has one role, in this order:

  IGNORED  chosen "Ignore" (a TV, a mirror, a poster…): a person drawn inside
           it (a reflection, a figure on a screen) is not a person — the
           detector drops the box, so nothing downstream (tracking, falls,
           no-motion, recording) sees it. Someone standing in front of it, in
           the room, is kept (common/zone_resolver.py, excludes). Never for a
           place where people walk, sit or lie.
  FLOOR    the ground, by name (floor_zone_keyword): a fallen person's head
           lands in it.
  REST     a bed, couch, sofa, recliner, by name (rest_zone_keywords): lying ON
           it, at bed height, is "Lying down" (a warning snapshot), not a fall;
           a fall out of it onto the floor is a fall.
  AREA     any other name: a place.

Ignoring is the installer's choice, never a guess from a name: a zone marked
"watch" is never ignored whatever it is called, and one marked "ignore" always
is. A name with an ignore word (ignore_zone_keywords: "TV wall", "Mirror") only
SUGGESTS it on the page — and decides it for a zone saved before the choice
existed (ignored unset), exactly as it did then. Names are read as WHOLE words
(a plural counts: "TVs", "couches"; "bedside" is not "bed").

Every zone that is not ignored is a place named in the alert and snapshot texts
("Fall detected in Bedroom (Bed)"). A furniture name (furniture_zone_keywords —
a bed, a table, a chair…) also gives the fall test a height reference.

Readers: common/zone_resolver.py (ignored, rest, the place to name),
common/floor_reference.py (floor, furniture), api/zone_routes.py (the zones
page shows each zone's role, and the role a name and choice will give).
"""

import re
from functools import lru_cache

from config.settings import settings

IGNORED, FLOOR, REST, AREA = "ignored", "floor", "rest", "area"

# role -> (label, what it does) — the zones page shows exactly these words.
_MEANING = {
    IGNORED: ("Ignored",
              "A person seen inside it (a reflection, someone on a screen) is not "
              "detected — no falls, no alerts for them. Someone standing in front "
              "of it, in the room, still is. For a TV, a mirror or a picture only."),
    FLOOR: ("Floor",
            "The ground: a fall is confirmed when the head reaches it. Named in "
            "alert and snapshot texts."),
    REST: ("Rest place",
           "A bed or a sofa: lying on it is sent as \"Lying down\" (a warning "
           "snapshot), not a fall. Falling out of it onto the floor is a fall."),
    AREA: ("Area",
           "A named place: named in alert and snapshot texts, e.g. "
           "\"in Kitchen (Fridge)\"."),
}


def _keywords(csv: str) -> tuple[str, ...]:
    return tuple(k.strip().lower() for k in (csv or "").split(",") if k.strip())


def _words(name: str) -> frozenset[str]:
    return frozenset(re.findall(r"[a-z0-9]+", (name or "").lower()))


def _named(words: frozenset[str], keywords: tuple[str, ...]) -> bool:
    """One of the keywords is a whole word of the name (or its plural)."""
    return any(k in words or k + "s" in words or k + "es" in words for k in keywords)


@lru_cache(maxsize=512)
def _role(name: str, ignored: bool | None, ignore: str, floor: str, rest: str) -> str:
    words = _words(name)
    if ignored is True or (ignored is None and _named(words, _keywords(ignore))):
        return IGNORED
    if _named(words, _keywords(floor)):
        return FLOOR
    if _named(words, _keywords(rest)):
        return REST
    return AREA


def role(name: str | None, ignored: bool | None = None) -> str:
    """IGNORED, FLOOR, REST or AREA for a zone's name and the installer's
    ignore choice (None = not chosen: the name decides). The settings are read
    on every call, so a changed keyword list applies at once."""
    return _role(name or "", ignored if isinstance(ignored, bool) else None,
                 settings.ignore_zone_keywords, settings.floor_zone_keyword,
                 settings.rest_zone_keywords)


def of(zone: dict) -> str:
    """The role of a stored zone (a zones.json entry)."""
    return role(zone.get("zone_name"), zone.get("ignored"))


def suggests_ignore(name: str | None) -> bool:
    """The name reads like a screen, a mirror or a picture — the page proposes
    "Ignore" for it."""
    return _named(_words(name or ""), _keywords(settings.ignore_zone_keywords))


def is_furniture(name: str | None, ignored: bool | None = None) -> bool:
    """A height reference for the fall test (furniture_zone_keywords). An
    ignored zone never is one."""
    return (role(name, ignored) != IGNORED
            and _named(_words(name or ""), _keywords(settings.furniture_zone_keywords)))


def describe(name: str | None, ignored: bool | None = None) -> dict:
    """A zone's name and ignore choice as the zones page shows them."""
    r = role(name, ignored)
    label, note = _MEANING[r]
    return {"name": name or "", "ignored": ignored if isinstance(ignored, bool) else None,
            "role": r, "label": label, "note": note,
            "named_in_texts": r != IGNORED, "height_reference": is_furniture(name, ignored),
            "suggest_ignore": suggests_ignore(name)}


def legend() -> list[dict]:
    """Every role, what it does, and the words that give it (for IGNORED, the
    words that SUGGEST it — the installer chooses)."""
    words = {IGNORED: _keywords(settings.ignore_zone_keywords),
             FLOOR: _keywords(settings.floor_zone_keyword),
             REST: _keywords(settings.rest_zone_keywords),
             AREA: ()}
    return [{"role": r, "label": _MEANING[r][0], "note": _MEANING[r][1],
             "words": list(words[r]), "chosen": r == IGNORED}
            for r in (IGNORED, FLOOR, REST, AREA)]


def height_words() -> list[str]:
    """The furniture words that give the fall test a height reference."""
    return list(_keywords(settings.furniture_zone_keywords))
