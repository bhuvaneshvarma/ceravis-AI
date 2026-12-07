from __future__ import annotations

"""
Runs MediaMTX as a supervised CHILD of this process — one systemd service
(ceravis.service) owns everything, the same pattern Frigate uses for go2rtc.

On start it writes data/mediamtx.yml from settings + the registered cameras,
spawns the binary, and a monitor thread respawns it (with backoff) if it ever
dies. stop() shuts it down GRACEFULLY with the app — SIGINT, because MediaMTX
(v1.9.x) catches only SIGINT: SIGTERM kills it outright (exit -15), cutting the
open recording segment and orphaning its FFmpeg children.

An outage is ONE event with a start and an end: "DOWN" once, with the real cause
(the signal or exit code plus MediaMTX's own last log lines), then "RECOVERED"
once the backbone has answered again for _STABLE_SECS. A crash-loop therefore
reports once instead of flooding, and the console never ends on a stale DOWN.

TLS: if the installer-generated cert pair exists (data/certs/server.crt/.key),
WebRTC is served over HTTPS — that's the link shared to the cloud.
Without certs (dev box) they fall back to plain HTTP and everything still runs.

If the binary itself is missing, `available` stays False and the rest of the
app degrades gracefully: ingestion reads cameras directly, recording and the
shared live links are disabled with one clear log line.
"""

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

# How long a respawned MediaMTX must keep answering before the outage is closed
# as RECOVERED. A child that answers and then dies again inside this window is
# still the SAME outage — a flapping backbone cannot flood the console.
_STABLE_SECS = 30.0

_abs = resolve_path

# MediaMTX's log is KEPT, not deleted: past 5 MB it becomes mediamtx.log.1 (and
# .1 becomes .2, the oldest dropped) — about a week at the bench's rate, read
# back by api/log_routes and the plain view (livestream.mediamtx_log_plain).
_LOG_MAX_BYTES = 5 * 1024 * 1024
_LOG_KEPT = 2
_LOG_CHECK_SECS = 60.0


def log_path() -> Path:
    """Where MediaMTX's own output lands — the ONE place its death is explained."""
    return _abs(settings.data_path) / "mediamtx.log"


def rotate_log(path: Path | None = None) -> bool:
    """Past 5 MB: copy the log to .1 (after moving .1 to .2) and empty it.
    Safe while MediaMTX runs: its output was opened for APPEND, so it writes on
    at the new end (logrotate's copytruncate). True when it rotated."""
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
    """Last few non-empty lines of MediaMTX's log.

    When the backbone is down this is the actual cause — "unknown field" (a
    config key this MediaMTX build rejects, so it exits on boot and NOTHING
    binds), "address already in use", a missing cert. Surfaced on /system/status
    so the reason is readable without SSH-ing to the device."""
    try:
        text = log_path().read_text(encoding="utf-8", errors="replace")
    except OSError:
        return []
    return [ln.strip() for ln in text.splitlines() if ln.strip()][-max(1, lines):]


def _exit_cause(code: int | None) -> str:
    """How the child ended, in words. A negative code is a signal: MediaMTX was
    killed from OUTSIDE this app (our own stop() never reaches here)."""
    if code is not None and code < 0:
        try:
            name = signal.Signals(-code).name
        except ValueError:
            name = f"signal {-code}"
        return f"was killed by {name} (from outside CERAVIS)"
    return f"exited (code {code})"


# The edge app's own HTTP listener on this device (serve.HTTP_PORT).
_APP_LOCAL_URL = "http://127.0.0.1:8000"


def _auth_lines() -> list[str]:
    """Who may watch (api/control_auth.media_decision): MediaMTX asks the app
    about every viewer — live video always takes a token — and lets its own
    API, metrics and pprof (loopback-only) by unasked."""
    return ["authMethod: http",
            f"authHTTPAddress: {_APP_LOCAL_URL}/api/v1/media/auth",
            "authHTTPExclude:",
            "- action: api",
            "- action: metrics",
            "- action: pprof",
            ""]


def _shutdown(proc: subprocess.Popen | None, timeout: float = 5.0) -> None:
    """Stop MediaMTX the way it can close cleanly: SIGINT is the ONLY signal it
    handles (finalises the recording segment, stops its FFmpeg children);
    SIGTERM would kill it outright. Hard kill only if it won't go in time.
    (Windows dev box: no SIGINT for a child — terminate() is all there is.)"""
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
        self._down_since: float | None = None    # monotonic start of an open outage
        self._started_at: float | None = None    # monotonic start of the running process
        self.restarts = 0                        # unplanned restarts since the app started
        self.available = False

    # ---- lifecycle ---------------------------------------------------
    def start(self) -> None:
        binary = settings.mediamtx_binary
        if not (os.path.isfile(binary) and os.access(binary, os.X_OK)):
            logger.warning(
                "MediaMTX binary not found at %s — media backbone disabled "
                "(direct camera reads; no recording, no shared live links). "
                "Run setup/install_mediamtx.sh on the device.", binary)
            # Loud on the monitor's sync console too — a dead backbone means
            # the live links pushed to the cloud are dead, silently.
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
        """How long the current MediaMTX process has run (None = not running)."""
        proc, since = self._proc, self._started_at
        if proc is None or since is None or proc.poll() is not None:
            return None
        return time.monotonic() - since

    def wait_ready(self, timeout: float = 15.0) -> bool:
        """Block until the control API answers (or timeout). Cameras get their
        readers started after this so the localhost restreams exist."""
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if is_up():
                return True
            time.sleep(0.3)
        return False

    # ---- child process -------------------------------------------------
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
            if not self._running:          # stop() raced the spawn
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
            if not self._running:          # our own stop() — not an outage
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
        # MediaMTX's own output goes to data/mediamtx.log — when it dies on boot
        # (bad config, port in use) the reason must be readable, not swallowed
        # by DEVNULL. Bounded: rotated past 5 MB (rotate_log), checked here and
        # once a minute while it runs. Opened for APPEND: rotation relies on it.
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
        """Open an outage — reported ONCE, however many respawns it takes."""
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

    # ---- config generation ----------------------------------------------
    def _write_config(self) -> None:
        """data/mediamtx.yml from settings + the currently registered cameras.
        Runtime changes (new camera, record on/off) go through the control API;
        this file is the state MediaMTX boots with."""
        crt = _abs(settings.mediamtx_cert_dir) / "server.crt"
        key = _abs(settings.mediamtx_cert_dir) / "server.key"
        tls = tls_enabled()     # one TLS decision — same check the links use

        record_path = _abs(settings.record_dir)
        record_path.mkdir(parents=True, exist_ok=True)

        lines = [
            "# GENERATED by CERAVIS (livestream/mediamtx_supervisor.py) — do not edit;",
            "# it is rewritten on every service start.",
            "logLevel: info",
            # writeQueueSize is deliberately LEFT AT THE DEFAULT. It was raised
            # to 2048 on the theory that the AI reader was being dropped for
            # being too slow — measurement then showed the AI reader was healthy
            # all along (steady fps, no reconnects, nothing in the log), so the
            # change was fixing a problem that did not exist. A deeper queue is
            # not free either: it lets MediaMTX hold packets for a reader that
            # has fallen behind and then release them in a burst, which is worse
            # for a real-time consumer than dropping it and letting it redial.
            # Raise it only against a logged "reader is too slow".
            "",
            "api: yes",
            f"apiAddress: 127.0.0.1:{settings.mediamtx_api_port}",
            "",
            *_auth_lines(),
            # No playback server: playback reads the recorded segments straight
            # off disk (media/recording_index), so MediaMTX never re-serves them.
            "",
            "rtsp: yes",
            # Loopback ONLY: every RTSP reader is on this device (the AI
            # readers, the AAC republisher). On all interfaces it handed every
            # camera to anyone on the home network, with no password. Browsers
            # and the tunnel use WebRTC below, never RTSP.
            f"rtspAddress: 127.0.0.1:{settings.mediamtx_rtsp_port}",
            # MediaMTX's key for allowed RTSP transports is `protocols` — an
            # unknown key (e.g. `rtspTransports`) makes MediaMTX exit on boot
            # with "unknown field", so NOTHING binds and every live link dies.
            "protocols: [tcp]",
            "",
            # No HLS: live is WebRTC only (owner, 2026-12-04). MediaMTX would ask
            # the app about every HLS request, and a live token starts ONE stream.
            "hls: no",
            "",
            "webrtc: yes",
            f"webrtcAddress: :{settings.mediamtx_webrtc_port}",
            # Hybrid transport, the CCTV model: SIGNALING is TCP (the WHEP
            # handshake on this HTTP port, carried through the frp tunnel), the
            # VIDEO is UDP and travels peer-to-peer (WebRTC/ICE) — it never
            # passes through the cloud. This one FIXED UDP port is that media
            # path; keeping it fixed keeps the home-NAT mapping stable so STUN
            # hole punching reaches off-LAN viewers.
            f"webrtcLocalUDPAddress: :{settings.mediamtx_webrtc_udp_port}",
            # Edge serves plaintext WebRTC; TLS terminates upstream at the cloud
            # Caddy in the fleet model (certs only exist here for LAN-direct).
            f"webrtcEncryption: {'yes' if tls else 'no'}",
        ]
        # WebRTC must advertise reachable ICE candidates. On the LAN the device's
        # own IP is that host; off-LAN, STUN adds the public reflexive candidate
        # so the UDP media can punch through home NAT straight to the viewer.
        ip = lan_ip()
        if ip:
            lines.append(f"webrtcAdditionalHosts: [{ip}]")
        stun = settings.mediamtx_stun_server.strip()
        if stun:
            lines += ["webrtcICEServers2:", f"  - url: {stun}"]
            # FUTURE (strict/symmetric NAT, ~10-20% of homes): add a TURN relay
            # as a SECOND ICE server so the minority that can't punch UDP falls
            # back to a relayed path — coturn on the same EC2 box, only that
            # minority relays media. Leave the shape here for when it lands:
            #   - url: turn:<host>:3478
            #     username: <user>
            #     password: <pass>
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
            # Pull every camera source over interleaved TCP — UDP-first drops the
            # big fragmented packets of 4K/H.265 feeds (blank/no frames).
            "  rtspTransport: tcp",
            f"  recordPath: {record_path}/%path/%Y-%m-%d_%H-%M-%S-%f",
            # MPEG-TS, not fmp4, on purpose: a TS segment is self-contained (no
            # separate init header), which makes each recorded file a VALID HLS
            # SEGMENT as-is. Playback therefore lists the stored files directly
            # instead of re-cutting a duplicate copy. See recording/index.
            "  recordFormat: mpegts",
            f"  recordSegmentDuration: {settings.record_segment_secs}s",
            # Rolling window: each person-clip self-deletes this many hours after
            # it was written, so the disk holds only the latest N hours of "who
            # was in frame" — never a full N hours of continuous footage.
            f"  recordDeleteAfter: {settings.record_retention_hours}h",
            "",
        ]
        cameras = [c for c in CameraConfig().get_all() if c.is_enabled]
        audio = audio_transcode_active()
        if cameras:
            lines.append("paths:")
            for cam in cameras:
                live = stream_path(cam.camera_id)      # '<edge_id>/<cam>' live path
                # The camera's ONE connection: what the AI reads (loopback RTSP),
                # what the live links and UI pages play, and what gets recorded.
                # Quoted because the name carries a '/'.
                lines += [
                    f'  "{live}":',
                    f"    source: {normalize_rtsp_url(cam.rtsp_url)}",
                    "    sourceOnDemand: no",
                    "    record: no",         # flipped at runtime on person detection
                ]
                # The AI's own pull, ONLY where the biggest stream is
                # unplayable in a browser so viewers had to take a smaller one.
                # Empty on every other camera = one connection, as before.
                ai_url = getattr(cam, "ai_rtsp_url", "")
                if ai_url:
                    lines += [
                        f"  {path_name(cam.camera_id)}-ai:",
                        f"    source: {normalize_rtsp_url(ai_url)}",
                        "    sourceOnDemand: no",
                        "    record: no",       # viewers' stream is what we record
                    ]

                # AAC republish — the slash-free path that actually gets recorded.
                # MediaMTX spawns + auto-restarts the FFmpeg (runOnInit); it copies
                # the video untouched (native quality, no encode, no second camera
                # pull) and re-encodes only the G.711 audio to AAC.
                if audio:
                    out = record_path_name(cam)        # slash-free <cam>-aac
                    src = record_source_name(cam)      # the full-resolution path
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
