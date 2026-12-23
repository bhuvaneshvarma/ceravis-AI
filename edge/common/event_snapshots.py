from __future__ import annotations

from pathlib import Path

from config.settings import resolve_path, settings


def events_root() -> Path:
    return resolve_path(settings.events_dir)


def snapshot_file(rel_path: str) -> Path | None:
    safe = Path(rel_path)
    if safe.is_absolute() or ".." in safe.parts:
        return None
    f = events_root() / safe
    return f if f.exists() else None
