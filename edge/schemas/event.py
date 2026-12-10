from pydantic import BaseModel


class Event(BaseModel):
    event_id: str
    event_type: str

    camera_id: str

    room_name: str

    zone_name: str | None = None

    timestamp: str

    snapshot_path: str | None = None

    # Phase B: a "significant motion" summary is first/middle/last frames. When
    # set, ALL of these are sent (as a 3-snapshot nest) with the alert; falls
    # back to [snapshot_path] when empty.
    snapshot_paths: list[str] | None = None

    video_path: str | None = None

    # A fall only: how far the hips lay below the person's own standing hip
    # height when the fall was confirmed, in torso lengths (about 1.5 on the
    # floor, under 1 on a bed or a seat); None when that is not known. The
    # enricher reads it to tell a fall from lying down on furniture. Transient.
    below_standing: float | None = None

    # Which tracked person this event is about (lets the enricher draw the
    # right box and resolve the area). Set by the rules.
    track_id: int | None = None

    # Optional rule-specific context (e.g. "kitchen → living room", or the
    # posture a no-transition held), folded into the message by the enricher.
    # Transient (not persisted).
    detail: str | None = None

    # How long the condition had held when the event fired — set by the rule
    # that measured it (stillness), so the text states the real elapsed time
    # ("No motion for 1 h 2 min") instead of a snapshot counter. Transient.
    duration_secs: float | None = None

    # How many people the event is about — person moving: everyone on that
    # camera who changed posture in the burst ("3 people moving in Lounge").
    # None = one. Set by the rule. Transient.
    people: int | None = None

    # Person moving only: how many changed posture on the OTHER cameras in the
    # same burst, by camera id — one merged alert for the whole home. The
    # enricher names their rooms ("1 moving in Living Room"). Transient.
    moving_elsewhere: dict[str, int] | None = None

    # Who ELSE was in frame at this instant, as an operator-facing phrase
    # ("1 other person in view"). Filled by EventEnricher from the live track
    # set, so one snapshot says plainly that the subject was not alone.
    co_present: str | None = None

    # Filled by EventEnricher: operator-facing alert fields.
    severity: str | None = None         # critical | warning | info
    title: str | None = None
    message: str | None = None