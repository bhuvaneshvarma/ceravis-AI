from __future__ import annotations

from config.settings import settings

_UNSET = object()


class RuleSet:
    __slots__ = ("name", "_prefix")

    def __init__(self, name: str, prefix: str = "") -> None:
        self.name = name
        self._prefix = prefix

    def __getattr__(self, key: str):
        if self._prefix:
            v = getattr(settings, self._prefix + key, _UNSET)
            if v is not _UNSET:
                return v
        return getattr(settings, key)

    def __repr__(self) -> str:
        return f"RuleSet({self.name})"


DAY = RuleSet("day")
NIGHT = RuleSet("night", "night_")


def for_ir(ir: bool) -> RuleSet:
    return NIGHT if ir else DAY


def for_camera(camera_id: str) -> RuleSet:
    from ingestion import illumination
    return for_ir(illumination.is_ir(camera_id))
