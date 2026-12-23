from __future__ import annotations

import logging
import os
import shutil
import signal
import subprocess
import threading
import time
from pathlib import Path

from common.net import lan_ip
from common.rtsp import normalize_rtsp_url
from config.settings import resolve_path, settings
from config.camera_config import CameraConfig
from integration import call_log
from livestream.mediamtx_client import (
    aac_republish_cmd, audio_transcode_active, is_up, path_name,
    record_path_name, record_source_name, stream_path, tls_enabled,
)


logger = logging.getLogger("media")

_STABLE_SECS = 30.0

_abs = resolve_path

_LOG_MAX_BYTES = 5 * 1024 * 1024
_LOG_KEPT = 2
_LOG_CHECK_SECS = 60.0


def log_path() -> Path:
    return _abs(settings.data_path) / "mediamtx.log"


def rotate_log(path: Path | None = None) -> bool:
    path = path or log_path()
    try:
        if not path.exists() or path.stat().st_size < _LOG_MAX_BYTES:
            return False
        for n in range(_LOG_KEPT, 1, -1):
            older = path.with_name(f"{path.name}.{n - 1}")
            if older.exists():
                os.replace(older, path.with_name(f"{path.name}.{n}"))
        shutil.copyfile(path, path.with_name(f"{path.name}.1"))
        with open(path, "r+b") as fh:
            fh.truncate(0)
        return True
    except OSError as exc:
        logger.warning("MediaMTX log not rotated: %s", exc)
        return False


def recent_log(lines: int = 12) -> list[str]:
    try:
        text = log_path().read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    return [ln.strip() for ln in text.splitlines() if ln.strip()][-max(1, lines):]


def _exit_cause(code: int | None) -> str:
    if code is not None and code < 0:
        try:
            name = signal.Signals(-code).name
        except ValueError:
            name = f"signal {-code}"
        return f"was killed by {name} (from outside CERAVIS)"
    return f"exited (code {code})"


_APP_LOCAL_URL = "http://127.0.0.1:8000"


def _auth_lines() -> list[str]:
    return ["authMethod: http",
            f"authHTTPAddress: {_APP_LOCAL_URL}/api/v1/media/auth",
            "authHTTPExclude:",
            "- action: api",
            "- action: metrics",
            "- action: pprof",
            ""]


def _shutdown(proc: subprocess.Popen | None, timeout: float = 5.0) -> None:
    if proc is None or proc.poll() is not None:
        return
    if os.name == "posix":
        proc.send_signal(signal.SIGINT)
    else:
        proc.terminate()
    try:
        proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=timeout)


class MediaMTXSupervisor:
    def __init__(self) -> None:
        self._proc: subprocess.Popen | None = None
        self._thread: threading.Thread | None = None
        self._running = False
        self._config_file = _abs(settings.data_path) / "mediamtx.yml"
        self._log_file = log_path()
        self._down_since: float | None = None
        self._started_at: float | None = None
        self.restarts = 0
        self.available = False

    def start(self) -> None:
        binary = settings.mediamtx_binary
        if not (os.path.isfile(binary) and os.access(binary, os.X_OK)):
            logger.warning(
                "MediaMTX binary not found at %s — media backbone disabled "
                "(direct camera reads; no recording, no shared live links). "
                "Run setup/install_mediamtx.sh on the device.", binary)
            call_log.record(
                "event", False,
                label="Media backbone DISABLED — live links & recording are dead",
                error="mediamtx binary missing — run: bash setup/"
                      "install_mediamtx.sh, then sudo systemctl restart ceravis")
            return
        self.available = True
        self._running = True
        self._thread = threading.Thread(
            target=self._run, daemon=True, name="mediamtx-supervisor")
        self._thread.start()

    def stop(self) -> None:
        self._running = False
        _shutdown(self._proc)
        logger.info("MediaMTX stopped")

    def join(self, timeout: float | None = None) -> None:
        if self._thread:
            self._thread.join(timeout)

    @property
    def uptime_secs(self) -> float | None:
        proc, since = self._proc, self._started_at
        if proc is None or since is None or proc.poll() is not None:
            return None
        return time.monotonic() - since

    def wait_ready(self, timeout: float = 15.0) -> bool:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if is_up():
                return True
            time.sleep(0.3)
        return False

    def _run(self) -> None:
        backoff = 1.0
        while self._running:
            try:
                proc = self._spawn()
            except Exception as exc:
                logger.exception("MediaMTX spawn failed")
                self._outage(f"could not start: {exc}")
                time.sleep(backoff)
                backoff = min(backoff * 2, 30.0)
                continue
            if not self._running:
                _shutdown(proc)
                return
            backoff = 1.0
            started_at = checked = time.monotonic()
            self._started_at = started_at
            while self._running and proc.poll() is None:
                time.sleep(1.0)
                if time.monotonic() - checked >= _LOG_CHECK_SECS:
                    checked = time.monotonic()
                    rotate_log(self._log_file)
                if (self._down_since is not None
                        and time.monotonic() - started_at >= _STABLE_SECS
                        and is_up()):
                    self._recovered()
            if not self._running:
                return
            cause = _exit_cause(proc.returncode)
            self.restarts += 1
            logger.warning("MediaMTX %s after %.0fs — restarting",
                           cause, time.monotonic() - started_at)
            self._outage(cause)
            time.sleep(backoff)
            backoff = min(backoff * 2, 30.0)

    def _spawn(self) -> subprocess.Popen:
        self._write_config()
        self._log_file.parent.mkdir(parents=True, exist_ok=True)
        rotate_log(self._log_file)
        with open(self._log_file, "ab") as log:
            self._proc = subprocess.Popen(
                [settings.mediamtx_binary, str(self._config_file)],
                stdout=log, stderr=subprocess.STDOUT,
            )
        logger.info("MediaMTX started (pid %s, log: %s)",
                    self._proc.pid, self._log_file)
        return self._proc

    def _outage(self, cause: str) -> None:
        if self._down_since is not None:
            return
        self._down_since = time.monotonic()
        call_log.record(
            "event", False,
            label="Media backbone DOWN — live view & recording are dead",
            error="mediamtx %s: %s" % (
                cause, " | ".join(recent_log(4)) or "see data/mediamtx.log"))

    def _recovered(self) -> None:
        down = time.monotonic() - self._down_since
        self._down_since = None
        logger.info("MediaMTX recovered after %.0fs", down)
        call_log.record(
            "event", True,
            label="INFO · Media backbone RECOVERED — live view & recording back "
                  "(down %.0fs)" % down)

    def _write_config(self) -> None:
        crt = _abs(settings.mediamtx_cert_dir) / "server.crt"
        key = _abs(settings.mediamtx_cert_dir) / "server.key"
        tls = tls_enabled()

        record_path = _abs(settings.record_dir)
        record_path.mkdir(parents=True, exist_ok=True)

        lines = [
            "# GENERATED by CERAVIS (livestream/mediamtx_supervisor.py) — do not edit;",
            "# it is rewritten on every service start.",
            "logLevel: info",
            "",
            "api: yes",
            f"apiAddress: 127.0.0.1:{settings.mediamtx_api_port}",
            "",
            *_auth_lines(),
            "",
            "rtsp: yes",
            f"rtspAddress: 127.0.0.1:{settings.mediamtx_rtsp_port}",
            "protocols: [tcp]",
            "",
            "hls: no",
            "",
            "webrtc: yes",
            f"webrtcAddress: :{settings.mediamtx_webrtc_port}",
            f"webrtcLocalUDPAddress: :{settings.mediamtx_webrtc_udp_port}",
            f"webrtcEncryption: {'yes' if tls else 'no'}",
        ]
        ip = lan_ip()
        if ip:
            lines.append(f"webrtcAdditionalHosts: [{ip}]")
        stun = settings.mediamtx_stun_server.strip()
        if stun:
            lines += ["webrtcICEServers2:", f"  - url: {stun}"]
        lines += [
            "",
            "rtmp: no",
            "srt: no",
            "",
        ]
        if tls:
            lines += [
                f"webrtcServerCert: {crt}",
                f"webrtcServerKey: {key}",
                "",
            ]
        lines += [
            "pathDefaults:",
            "  rtspTransport: tcp",
            f"  recordPath: {record_path}/%path/%Y-%m-%d_%H-%M-%S-%f",
            "  recordFormat: mpegts",
            f"  recordSegmentDuration: {settings.record_segment_secs}s",
            f"  recordDeleteAfter: {settings.record_retention_hours}h",
            "",
        ]
        cameras = [c for c in CameraConfig().get_all() if c.is_enabled]
        audio = audio_transcode_active()
        if cameras:
            lines.append("paths:")
            for cam in cameras:
                live = stream_path(cam.camera_id)
                lines += [
                    f'  "{live}":',
                    f"    source: {normalize_rtsp_url(cam.rtsp_url)}",
                    "    sourceOnDemand: no",
                    "    record: no",
                ]
                ai_url = getattr(cam, "ai_rtsp_url", "")
                if ai_url:
                    lines += [
                        f"  {path_name(cam.camera_id)}-ai:",
                        f"    source: {normalize_rtsp_url(ai_url)}",
                        "    sourceOnDemand: no",
                        "    record: no",
                    ]

                if audio:
                    out = record_path_name(cam)
                    src = record_source_name(cam)
                    lines += [
                        f"  {out}:",
                        f"    runOnInit: {aac_republish_cmd(src, out)}",
                        "    runOnInitRestart: yes",
                        "    record: no",
                    ]
        self._config_file.parent.mkdir(parents=True, exist_ok=True)
        self._config_file.write_text("\n".join(lines) + "\n", encoding="utf-8")
        logger.info("MediaMTX config written (%d camera path(s), tls=%s, "
                    "aac_audio=%s)", len(cameras), tls, audio)
