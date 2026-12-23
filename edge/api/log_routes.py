from __future__ import annotations

import json

from fastapi import APIRouter, HTTPException

from common.logbook import Logbook, log_dir
from config.settings import settings
from livestream.mediamtx_log_plain import translate, without_edge_id
from livestream.viewers import LOG_NAME as VIEWERS_LOG, viewers
from recording.playback_sessions import LOG_NAME as PLAYBACK_LOG, sessions as playbacks
from rules.system_rule import LOG_NAME as SYSTEM_LOG

router = APIRouter(prefix="/api/v1/logs", tags=["logs"])

MAX_LINES = 300
PLAIN_LINES = 6000
_FILES = {
    "incoming": ("logs/incoming.jsonl", 5),
    "mediamtx": ("mediamtx.log", 2),
    "viewers": (f"logs/{VIEWERS_LOG}", 3),
    "playback": (f"logs/{PLAYBACK_LOG}", 3),
    "system": (f"logs/{SYSTEM_LOG}", 3),
}


def _book(name: str) -> Logbook:
    rel, backups = _FILES[name]
    folder, _, file = rel.rpartition("/")
    base = log_dir(settings.data_path) if folder == "logs" else settings.data_path
    return Logbook(base / file, max_bytes=0, backups=backups)


@router.get("/{name}")
def read_log(name: str, limit: int = 50, since: str | None = None, plain: bool = False):
    if name not in _FILES:
        raise HTTPException(404, f"no log named {name!r}; one of: {', '.join(_FILES)}")
    book = _book(name)
    version = book.version()
    now = (viewers.watching() if name == "viewers"
           else playbacks.playing() if name == "playback" else [])
    if name in ("viewers", "playback") and (version or now):
        version = f"{version or 0}+{(viewers if name == 'viewers' else playbacks).revision}"
    if version is None:
        return {"name": name, "version": None, "entries": []}
    if since and since == version:
        return {"name": name, "version": version, "unchanged": True}
    limit = max(1, min(int(limit), MAX_LINES))
    if name == "mediamtx" and plain:
        return {"name": name, "version": version, "plain": True,
                **translate(book.tail(PLAIN_LINES), limit, viewers.by_session())}
    entries = now[:limit]
    rows = book.tail(limit - len(entries))
    for row in reversed(rows):
        if name == "mediamtx":
            entries.append({"line": without_edge_id(row)})
            continue
        try:
            entries.append(json.loads(row))
        except ValueError:
            continue
    return {"name": name, "version": version, "entries": entries}
