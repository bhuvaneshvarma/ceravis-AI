from __future__ import annotations

import re
from datetime import datetime

_HELD = {"no_motion", "no_motion_snapshot", "no_transition_snapshot"}
_SYSTEM = {"system_alert", "system_restored"}
_MOVES = {"room_transition", "area_transition"}


def place(name: str | None) -> str:
    text = re.sub(r"[_\s]+", " ", name or "").strip()
    if text and (text.isupper() or text.islower()):
        text = " ".join(w[:1].upper() + w[1:].lower() for w in text.split())
    return text


def duration(secs: float) -> str:
    hours, mins = divmod(int(round(max(secs, 0.0) / 60.0)), 60)
    if not hours:
        return f"{mins} min"
    return f"{hours} h {mins} min" if mins else f"{hours} h"


def stamp(when: datetime | str) -> str:
    if isinstance(when, str):
        try:
            when = datetime.fromisoformat(when)
        except ValueError:
            return when
    return f"{when:%I:%M %p}".lstrip("0") + f", {when.day} {when:%b %Y}"


def headline(event) -> str:
    et = (event.event_type or "").lower()
    title = event.title or et.replace("_", " ").capitalize()
    room, zone = place(event.room_name), place(event.zone_name)
    frm, _, to = (event.detail or "").partition("→")
    frm, to = place(frm), place(to)

    if et in _SYSTEM and event.detail:
        text = f"{title}: {event.detail}"
        if getattr(event, "duration_secs", None):
            text += f" (for {duration(event.duration_secs)})"
    elif et in _MOVES and frm and to:
        text = f"Moved from {frm} to {to}"
        if et == "area_transition" and room:
            text += f" in {room}"
    else:
        if et in _HELD and getattr(event, "duration_secs", None):
            title = f"{title} for {duration(event.duration_secs)}"
        people = getattr(event, "people", None) or 1
        if et == "person_motion_snapshot" and people > 1:
            title = f"{people} people moving"
            zone = ""
        where = f"{room} ({zone})" if room and zone else room or zone
        text = f"{title} in {where}" if where else title
        if et == "no_transition_snapshot" and event.detail:
            text += f" · still {event.detail}"
    if event.co_present:
        text += f" · {event.co_present}"
    if et == "person_motion_snapshot" and event.detail:
        text += f" · {event.detail}"
    return text


def describe(event, extra: str | None = None) -> str:
    line = headline(event) + (f" · {extra}" if extra else "")
    when = stamp(event.timestamp or "")
    return f"{line}\n{when}" if when else line
