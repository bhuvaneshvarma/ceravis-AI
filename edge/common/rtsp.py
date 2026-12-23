from __future__ import annotations

import os
import time

from urllib.parse import quote, unquote, urlsplit, urlunsplit


def grab_one_frame(url: str, timeout_secs: float = 8.0):
    import cv2

    url = normalize_rtsp_url(url)
    if not url:
        return None
    os.environ["OPENCV_FFMPEG_CAPTURE_OPTIONS"] = "rtsp_transport;tcp"
    cap = cv2.VideoCapture(url, cv2.CAP_FFMPEG)
    if not cap.isOpened():
        cap.release()
        return None
    try:
        cap.set(cv2.CAP_PROP_BUFFERSIZE, 1)
    except cv2.error:
        pass
    frame = None
    deadline = time.monotonic() + max(0.5, timeout_secs)
    while time.monotonic() < deadline:
        ok, f = cap.read()
        if ok and f is not None:
            frame = f
            break
        time.sleep(0.05)
    cap.release()
    return frame


def observe_stream(url: str, timeout_secs: float = 8.0) -> dict | None:
    import shutil
    import subprocess

    from config.settings import settings

    url = normalize_rtsp_url(url)
    if not url:
        return None
    exe = settings.ffmpeg_binary.replace("ffmpeg", "ffprobe")
    if not shutil.which(exe):
        return None
    cmd = [exe, "-v", "error", "-rtsp_transport", "tcp",
           "-select_streams", "v:0",
           "-show_entries", "stream=codec_name,profile,width,height",
           "-of", "default=nw=1:nk=1", url]
    try:
        out = subprocess.run(cmd, capture_output=True, text=True,
                             timeout=max(2.0, timeout_secs))
    except (OSError, subprocess.SubprocessError):
        return None
    lines = [ln.strip() for ln in (out.stdout or "").splitlines() if ln.strip()]
    if out.returncode != 0 or len(lines) < 4:
        return None
    codec, profile, width, height = lines[0], lines[1], lines[2], lines[3]
    try:
        return {"codec": codec.lower(), "profile": profile,
                "width": int(width), "height": int(height)}
    except ValueError:
        return None


def normalize_rtsp_url(url: str) -> str:
    url = (url or "").strip()
    if "://" not in url or "@" not in url:
        return url
    parts = urlsplit(url)
    netloc = parts.netloc
    if "@" not in netloc:
        return url
    userinfo, _, hostport = netloc.rpartition("@")
    if not userinfo or not hostport:
        return url
    user, sep, pw = userinfo.partition(":")
    cred = quote(unquote(user), safe="")
    if sep:
        cred += ":" + quote(unquote(pw), safe="")
    return urlunsplit(parts._replace(netloc=f"{cred}@{hostport}"))


def without_login(url: str) -> str:
    if not url or "@" not in url:
        return url
    p = urlsplit(url)
    host = (p.hostname or "") + (f":{p.port}" if p.port else "")
    return urlunsplit(p._replace(netloc=host))


def host_of(url: str) -> str:
    try:
        return urlsplit(url or "").hostname or ""
    except ValueError:
        return ""
