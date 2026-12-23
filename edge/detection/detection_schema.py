from __future__ import annotations

from datetime import datetime
from enum import Enum

from pydantic import BaseModel
from pydantic import Field


class DetectionClass(str, Enum):
    PERSON = "person"


class BoundingBox(BaseModel):
    x1: float
    y1: float
    x2: float
    y2: float

    @property
    def width(self) -> float:
        return self.x2 - self.x1

    @property
    def height(self) -> float:
        return self.y2 - self.y1

    @property
    def area(self) -> float:
        return self.width * self.height


class Detection(BaseModel):
    camera_id: str

    frame_id: int

    timestamp: datetime

    class_id: int

    class_name: DetectionClass

    confidence: float = Field(
        ge=0.0,
        le=1.0,
    )

    bbox: BoundingBox


class DetectionResult(BaseModel):
    camera_id: str

    frame_id: int

    timestamp: datetime

    detections: list[Detection]

    frame_w: int = 0
    frame_h: int = 0

    weak: list[Detection] = Field(default_factory=list)
