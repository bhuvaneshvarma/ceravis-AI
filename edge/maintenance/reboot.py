from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import secrets
import subprocess
import threading
from datetime import datetime, timedelta
from pathlib import Path

from common import clock
from common.atomic import write_json_atomic
from config.settings import settings
from integration import call_log


logger = logging.getLogger("maintenance.reboot")

_ALGO = "pbkdf2_sha256"
_ITERATIONS = 260_000
_SALT_BYTES = 16
_MIN_PASSWORD_LEN = 8

_DATA = settings.data_path
_AUTH_FILE = _DATA / "reboot_auth.json"
_MARKER_FILE = _DATA / "last_reboot.json"
_BOOT_FILE = _DATA / "boot_state.json"

_lock = threading.Lock()

_last_boot: dict = {"reason": "unknown", "at": None}


def _read_auth() -> dict:
    if not _AUTH_FILE.exists():
        return {}
    try:
        return json.loads(_AUTH_FILE.read_text())
    except Exception:
        logger.warning("unreadable %s — the manual reboot stays locked", _AUTH_FILE,
                       exc_info=True)
        return {}


def _write_auth(data: dict) -> None:
    write_json_atomic(_AUTH_FILE, data, mode=0o600)


def _derive(password: str, salt: bytes, iterations: int) -> bytes:
    return hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, iterations)


def has_password() -> bool:
    a = _read_auth()
    return bool(a.get("hash") and a.get("salt"))


def set_password(password: str) -> None:
    if len(password or "") < _MIN_PASSWORD_LEN:
        raise ValueError(
            f"reboot password must be at least {_MIN_PASSWORD_LEN} characters")
    salt = secrets.token_bytes(_SALT_BYTES)
    digest = _derive(password, salt, _ITERATIONS)
    _write_auth({
        "algo": _ALGO,
        "iterations": _ITERATIONS,
        "salt": base64.b64encode(salt).decode(),
        "hash": base64.b64encode(digest).decode(),
        "set_at": clock.now_iso(),
        "failures": 0,
        "locked_until": None,
    })
    logger.info("reboot password set")


def lockout_remaining() -> float:
    a = _read_auth()
    until = a.get("locked_until")
    if not until:
        return 0.0
    try:
        left = (datetime.fromisoformat(until) - clock.now()).total_seconds()
    except Exception:
        return 0.0
    return max(0.0, left)


def verify_password(password: str) -> tuple[bool, str | None]:
    a = _read_auth()
    if not (a.get("hash") and a.get("salt")):
        return False, ("no reboot password is set on this device — "
                       "run setup/set_reboot_password.py")

    left = lockout_remaining()
    if left > 0:
        return False, f"too many failed attempts — locked for {int(left)}s"

    try:
        salt = base64.b64decode(a["salt"])
        expected = base64.b64decode(a["hash"])
        iterations = int(a.get("iterations") or _ITERATIONS)
    except Exception:
        logger.exception("reboot auth file unreadable")
        return False, "reboot auth file is corrupt — re-run set_reboot_password.py"

    ok = hmac.compare_digest(_derive(password or "", salt, iterations), expected)

    with _lock:
        a = _read_auth()
        if ok:
            a["failures"] = 0
            a["locked_until"] = None
        else:
            a["failures"] = int(a.get("failures") or 0) + 1
            if a["failures"] >= settings.reboot_max_attempts:
                a["locked_until"] = (
                    clock.now()
                    + timedelta(seconds=settings.reboot_lockout_secs)).isoformat()
                a["failures"] = 0
                logger.warning("reboot: locked out after %d failed attempts",
                               settings.reboot_max_attempts)
        _write_auth(a)

    return (True, None) if ok else (False, "incorrect reboot password")


def safety_block(outbox=None) -> str | None:
    if not settings.reboot_defer_on_pending_alerts:
        return None
    if outbox is None:
        return None
    try:
        pending = int(outbox.stats().get("pending_alerts") or 0)
    except Exception:
        logger.exception("reboot: could not read outbox stats")
        return None
    if pending > 0:
        return (f"{pending} undelivered alert(s) still queued for the cloud — "
                f"rebooting now would delay them by the boot time")
    return None


_MIN_TRUSTWORTHY_YEAR = 2024


def clock_trustworthy(now_local: datetime | None = None) -> bool:
    n = now_local or clock.now()
    return n.year >= _MIN_TRUSTWORTHY_YEAR


def clock_synchronized() -> bool | None:
    try:
        if Path("/run/systemd/timesync/synchronized").exists():
            return True
    except Exception:
        pass
    try:
        r = subprocess.run(
            ["timedatectl", "show", "-p", "NTPSynchronized", "--value"],
            capture_output=True, text=True, timeout=5)
        if r.returncode == 0:
            v = r.stdout.strip().lower()
            if v in ("yes", "true", "1"):
                return True
            if v in ("no", "false", "0"):
                return False
    except Exception:
        pass
    return None


def uptime_secs() -> float | None:
    try:
        with open("/proc/uptime", encoding="ascii") as fh:
            return float(fh.read().split()[0])
    except Exception:
        return None


def in_reboot_window(now_local: datetime | None = None,
                     grace_mins: int = 20) -> bool:
    n = now_local or clock.now()
    start = settings.reboot_window_start_hour % 24
    minutes = n.hour * 60 + n.minute
    lo = start * 60
    hi = lo + 60 + max(0, grace_mins)
    if hi <= 24 * 60:
        return lo <= minutes < hi
    return minutes >= lo or minutes < (hi - 24 * 60)


def scheduled_decision(now_local: datetime | None = None,
                       uptime: float | None = None,
                       outbox=None) -> dict:
    now_local = now_local or clock.now()
    if uptime is None:
        uptime = uptime_secs()
    min_up = settings.reboot_min_uptime_secs
    gates = {
        "enabled": bool(settings.reboot_scheduled_enabled),
        "clock_trustworthy": clock_trustworthy(now_local),
        "in_window": in_reboot_window(now_local),
        "uptime_ok": uptime is None or uptime >= min_up,
        "safety_clear": safety_block(outbox) is None,
    }
    reasons = {
        "enabled": "scheduled reboot disabled (REBOOT_SCHEDULED_ENABLED=false)",
        "clock_trustworthy": (f"clock reads {now_local.isoformat(timespec='seconds')} "
                              f"(year {now_local.year}) — not corrected from the "
                              f"1970 boot clock yet"),
        "in_window": (f"fired at {now_local.strftime('%H:%M')}, outside the "
                      f"{settings.reboot_window_start_hour % 24:02d}:00–"
                      f"{(settings.reboot_window_start_hour + 1) % 24:02d}:00 "
                      f"window (clock step, not the schedule)"),
        "uptime_ok": (f"only {uptime:.0f}s since boot (< {min_up:.0f}s) — too soon "
                      f"after a boot to reboot again"
                      if uptime is not None else "uptime unknown"),
        "safety_clear": safety_block(outbox) or "an alert is still queued",
    }
    first_fail = next((k for k in gates if not gates[k]), None)
    weekly = (uptime is None
              or uptime >= settings.reboot_interval_days * 86400.0 - 3600.0)
    action = "reboot" if weekly else "refresh"
    clear = first_fail is None
    return {
        "action": action,
        "reboot": clear and action == "reboot",
        "refresh": clear and action == "refresh",
        "reason": (("all gates clear — rebooting" if action == "reboot"
                    else "all gates clear — refreshing")
                   if clear else reasons[first_fail]),
        "failed_gate": first_fail,
        "gates": gates,
        "now_local": now_local.isoformat(timespec="seconds"),
        "uptime_secs": uptime,
    }


def _write_marker(reason: str, actor: str) -> None:
    try:
        write_json_atomic(_MARKER_FILE, {
            "at": clock.now_iso(), "reason": reason, "actor": actor,
        })
    except Exception:
        logger.exception("reboot: could not write the marker")


def boot_report() -> dict | None:
    data = None
    try:
        if _MARKER_FILE.exists():
            data = json.loads(_MARKER_FILE.read_text())
            _MARKER_FILE.unlink()
    except Exception:
        logger.exception("reboot: could not read the boot marker")
    _classify_boot(data)
    if data is None:
        return None
    logger.info("device is back up after a %s reboot requested at %s by %s",
                data.get("reason", "?"), data.get("at", "?"),
                data.get("actor", "?"))
    call_log.record(
        "event", True,
        label=f"INFO · Device restarted · {data.get('reason', 'reboot')}")
    return data


def _classify_boot(marker: dict | None) -> None:
    global _last_boot
    current = _read("/proc/sys/kernel/random/boot_id")
    try:
        prev = json.loads(_BOOT_FILE.read_text())
    except (OSError, ValueError):
        prev = {}
    if current and prev.get("boot_id") == current:
        _last_boot = prev.get("last_boot") or _last_boot
    else:
        if marker:
            reason = ("scheduled_reboot" if "scheduled" in str(marker.get("reason", ""))
                      else "manual_reboot")
        elif prev.get("clean_stop"):
            reason = "system_restart"
        else:
            reason = "unexpected_restart" if prev else "unknown"
        _last_boot = {"reason": reason, "at": _boot_time()}
        if reason == "unexpected_restart":
            logger.warning("device restarted UNEXPECTEDLY (power cut or system crash)")
            call_log.record("event", False,
                            label="Device restarted unexpectedly (power cut or system crash)")
    _save_boot(current, clean_stop=False)


def mark_clean_stop() -> None:
    _save_boot(_read("/proc/sys/kernel/random/boot_id"), clean_stop=True)


def last_boot() -> dict:
    return dict(_last_boot)


def _save_boot(boot_id: str, clean_stop: bool) -> None:
    try:
        write_json_atomic(_BOOT_FILE, {"boot_id": boot_id, "last_boot": _last_boot,
                                       "clean_stop": clean_stop})
    except Exception:
        logger.exception("reboot: could not record this boot")


def _boot_time() -> str | None:
    try:
        uptime = float(_read("/proc/uptime").split()[0])
    except (IndexError, ValueError):
        return None
    return (clock.now() - timedelta(seconds=uptime)).isoformat(timespec="seconds")


def _read(path: str) -> str:
    try:
        return Path(path).read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def perform(reason: str, actor: str, *, delay_secs: float | None = None) -> None:
    delay = settings.reboot_delay_secs if delay_secs is None else delay_secs
    logger.warning("REBOOT requested (%s by %s) — going down in %.0fs",
                   reason, actor, delay)
    call_log.record("event", True,
                    label=f"INFO · Device rebooting · {reason} ({actor})")
    _write_marker(reason, actor)

    def _go() -> None:
        try:
            r = subprocess.run(settings.reboot_command.split(), timeout=30,
                               check=False, capture_output=True, text=True)
            if r.returncode != 0:
                logger.error("reboot command exited %d without rebooting: %s",
                             r.returncode,
                             (r.stderr or r.stdout or "").strip()[:200])
                call_log.record(
                    "event", False,
                    label="Scheduled reboot command was REFUSED — device stayed up",
                    error=(r.stderr or r.stdout or "").strip()[:200]
                    or "check the NOPASSWD sudoers rule for /bin/systemctl reboot")
        except Exception:
            logger.exception("reboot command failed — device stayed up")

    if delay > 0:
        t = threading.Timer(delay, _go)
        t.daemon = True
        t.start()
    else:
        _go()


def _systemd_timer_status() -> dict:
    out: dict = {"installed": False, "next_run": None, "last_run": None}
    try:
        r = subprocess.run(
            ["systemctl", "show", "ceravis-reboot.timer",
             "-p", "NextElapseUSecRealtime", "-p", "LastTriggerUSecRealtime",
             "-p", "LoadState"],
            capture_output=True, text=True, timeout=5)
    except Exception:
        return out
    if r.returncode != 0:
        return out
    props = dict(
        line.split("=", 1) for line in r.stdout.splitlines() if "=" in line)
    out["installed"] = props.get("LoadState") == "loaded"
    for key, name in (("NextElapseUSecRealtime", "next_run"),
                      ("LastTriggerUSecRealtime", "last_run")):
        raw = (props.get(key) or "").strip()
        if raw and raw not in ("0", "n/a", "infinity"):
            out[name] = raw
    return out


def status(outbox=None) -> dict:
    marker = None
    try:
        if _MARKER_FILE.exists():
            marker = json.loads(_MARKER_FILE.read_text())
    except Exception:
        marker = None
    block = safety_block(outbox)
    lock_left = lockout_remaining()
    return {
        "scheduled": {
            "enabled": settings.reboot_scheduled_enabled,
            "window": (f"{settings.reboot_window_start_hour:02d}:00–"
                       f"{settings.reboot_window_start_hour + 1:02d}:00 "
                       f"device-local, randomised"),
            **_systemd_timer_status(),
        },
        "password": {
            "set": has_password(),
            "locked_out": lock_left > 0,
            "lockout_secs_remaining": round(lock_left, 1),
        },
        "clock": {
            "trustworthy": clock_trustworthy(),
            "synchronized": clock_synchronized(),
            "now_local": clock.now_iso(),
            "in_window_now": in_reboot_window(),
            "uptime_secs": uptime_secs(),
        },
        "safe_to_reboot": block is None,
        "blocked_reason": block,
        "pending_marker": marker,
    }
