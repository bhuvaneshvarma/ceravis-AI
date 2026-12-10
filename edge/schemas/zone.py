from pydantic import BaseModel


class Zone(BaseModel):
    zone_id: str
    camera_id: str
    zone_name: str
    polygon: list[list[int]]
    # The installer's choice on the zones page: True = ignore the area (a TV, a
    # mirror — nobody inside is detected), False = watch the people in it.
    # None = not chosen (a zone saved before the choice existed): its name
    # decides, as it did then (common/zone_roles.py).
    ignored: bool | None = None