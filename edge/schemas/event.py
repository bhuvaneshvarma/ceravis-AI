from pydantic import BaseModel


class Event(BaseModel):
    event_id: str
    event_type: str

    camera_id: str

    room_name: str

    zone_name: str | None = None

    timestamp: str

    snapshot_path: str | None = None

    snapshot_paths: list[str] | None = None

    video_path: str | None = None

    below_standing: float | None = None

    track_id: int | None = None

    detail: str | None = None

    duration_secs: float | None = None

    people: int | None = None

    moving_elsewhere: dict[str, int] | None = None

    co_present: str | None = None

    severity: str | None = None
    title: str | None = None
    message: str | None = None
