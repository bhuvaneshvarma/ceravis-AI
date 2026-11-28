from __future__ import annotations

"""
What a zone's NAME means to the analytics — the one place that reads it.

A zone is a polygon drawn on a camera and named by the installer (the zones
page, the setup wizard). Its name, read as WHOLE words (a plural counts:
"TVs", "couches"; "bedside" is not "bed"), gives it one role, in this order:

  IGNORED  a TV, a mirror, a poster… (ignore_zone_keywords): a person whose
           FEET are inside is not a person — the detector drops the box, so
           nothing downstream (tracking, falls, no-motion, recording) sees it.
           Never draw one where people walk or sit.
  FLOOR    the ground (floor_zone_keyword): a fallen person's head lands in it.
  REST     a bed, couch, sofa, recliner (rest_zone_keywords): lying ON it, at
           bed height, is "Lying down" (a warning snapshot), not a fall; a fall
           out of it onto the floor is a fall.
  AREA     any other name: a place.

Every zone that is not ignored is a place named in the alert and snapshot texts
("Fall detected in Bedroom (Bed)"). A furniture name (furniture_zone_keywords —
a bed, a table, a chair…) also gives the fall test a height reference.

Readers: common/zone_resolver.py (ignored, rest, the place to name),
common/floor_reference.py (floor, furniture), api/zone_routes.py (the zones
page shows each zone's role, and the role of a name as it is typed).
"""

import re
from functools import lru_cache

from config.settings import settings

IGNORED, FLOOR, REST, AREA = "ignored", "floor", "rest", "area"

# role -> (label, what it does) — the zones page shows exactly these words.
_MEANING = {
    IGNORED: ("Ignored",
              "Nobody with their feet inside it is detected: for a TV, a mirror or "
              "a picture of people. Never draw it where people walk or sit."),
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
def _role(name: str, ignore: str, floor: str, rest: str) -> str:
    words = _words(name)
    if _named(words, _keywords(ignore)):
        return IGNORED
    if _named(words, _keywords(floor)):
        return FLOOR
    if _named(words, _keywords(rest)):
        return REST
    return AREA


def role(name: str | None) -> str:
    """IGNORED, FLOOR, REST or AREA for a zone name (the settings are read on
    every call, so a changed keyword list applies at once)."""
    return _role(name or "", settings.ignore_zone_keywords,
                 settings.floor_zone_keyword, settings.rest_zone_keywords)


def is_furniture(name: str | None) -> bool:
    """A height reference for the fall test (furniture_zone_keywords). An
    ignored zone never is one."""
    return (role(name) != IGNORED
            and _named(_words(name or ""), _keywords(settings.furniture_zone_keywords)))


def describe(name: str | None) -> dict:
    """A zone name as the zones page shows it."""
    r = role(name)
    label, note = _MEANING[r]
    return {"name": name or "", "role": r, "label": label, "note": note,
            "named_in_texts": r != IGNORED, "height_reference": is_furniture(name)}


def legend() -> list[dict]:
    """Every role, what it does, and the words that give it."""
    words = {IGNORED: _keywords(settings.ignore_zone_keywords),
             FLOOR: _keywords(settings.floor_zone_keyword),
             REST: _keywords(settings.rest_zone_keywords),
             AREA: ()}
    return [{"role": r, "label": _MEANING[r][0], "note": _MEANING[r][1],
             "words": list(words[r])} for r in (IGNORED, FLOOR, REST, AREA)]


def height_words() -> list[str]:
    """The furniture words that give the fall test a height reference."""
    return list(_keywords(settings.furniture_zone_keywords))
