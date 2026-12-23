from __future__ import annotations

import re
from functools import lru_cache

from config.settings import settings

IGNORED, REST, AREA = "ignored", "rest", "area"

_BROAD = ("floor",)

_MEANING = {
    IGNORED: ("Ignored",
              "A person seen inside it (a reflection, someone on a screen) is not "
              "detected — no falls, no alerts for them. Someone standing in front "
              "of it, in the room, still is. For a TV, a mirror or a picture only."),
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
    return any(k in words or k + "s" in words or k + "es" in words for k in keywords)


@lru_cache(maxsize=512)
def _role(name: str, ignored: bool | None, ignore: str, rest: str) -> str:
    words = _words(name)
    if ignored is True or (ignored is None and _named(words, _keywords(ignore))):
        return IGNORED
    if _named(words, _keywords(rest)) and not _named(words, _BROAD):
        return REST
    return AREA


def role(name: str | None, ignored: bool | None = None) -> str:
    return _role(name or "", ignored if isinstance(ignored, bool) else None,
                 settings.ignore_zone_keywords, settings.rest_zone_keywords)


def of(zone: dict) -> str:
    return role(zone.get("zone_name"), zone.get("ignored"))


def suggests_ignore(name: str | None) -> bool:
    return _named(_words(name or ""), _keywords(settings.ignore_zone_keywords))


def is_broad(name: str | None) -> bool:
    return _named(_words(name or ""), _BROAD)


def describe(name: str | None, ignored: bool | None = None) -> dict:
    r = role(name, ignored)
    label, note = _MEANING[r]
    return {"name": name or "", "ignored": ignored if isinstance(ignored, bool) else None,
            "role": r, "label": label, "note": note,
            "named_in_texts": r != IGNORED,
            "suggest_ignore": suggests_ignore(name)}


def legend() -> list[dict]:
    words = {IGNORED: _keywords(settings.ignore_zone_keywords),
             REST: _keywords(settings.rest_zone_keywords),
             AREA: ()}
    return [{"role": r, "label": _MEANING[r][0], "note": _MEANING[r][1],
             "words": list(words[r]), "chosen": r == IGNORED}
            for r in (IGNORED, REST, AREA)]
