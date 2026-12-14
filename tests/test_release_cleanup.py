"""A production device keeps ONE release, and talks to the pilot app server
(owner, 2026-12-14) — setup/lib.sh, run for real against a stand-in device:

  1. prune_releases: once the release in use is healthy, every other release
     (a 1.x one with its ReID / face models, an older 2.0) and the leftovers of
     earlier runs are removed; the release in use is never touched; nothing is
     removed when /opt/ceravis/current is not the release named;
  2. release_app_server: a ceravis drop-in that points the app server
     elsewhere loses that line; one left with no setting is removed; other
     settings stay;
  3. install.sh and update.sh call both, and remove older releases only when
     the new one is healthy; install.sh reuses the engines already on the device.

    python tests/test_release_cleanup.py
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BASH = shutil.which("bash")
failures: list[str] = []


def check(label: str, ok: bool, detail: str = "") -> None:
    print(f"  {'ok  ' if ok else 'FAIL'}  {label}" + (f"  — {detail[-300:]}" if detail and not ok else ""))
    if not ok:
        failures.append(label)


def bp(p: Path) -> str:
    """A path as Git Bash on Windows spells it."""
    t = p.as_posix()
    return f"/{t[0].lower()}{t[2:]}" if os.name == "nt" and t[1:2] == ":" else t


def read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def lib_run(tmp: Path, call: str) -> subprocess.CompletedProcess:
    stubs = tmp / "stubs"
    stubs.mkdir(exist_ok=True)
    for name, body in {"sudo": '"$@"\n',
                       "systemctl": f'echo "systemctl $*" >> "{bp(tmp / "did.log")}"\n'}.items():
        (stubs / name).write_bytes(("#!/bin/sh\n" + body).encode())
        (stubs / name).chmod(0o755)
    env = (f'export PATH="{bp(stubs)}:$PATH" CERAVIS_LAYOUT_FILE=/nonexistent '
           f'CERAVIS_RELEASES_DIR="{bp(tmp / "opt/releases")}" CERAVIS_UNIT_DIR="{bp(tmp / "units")}"; ')
    return subprocess.run([BASH, "-c", env + f'. "{bp(ROOT / "setup/lib.sh")}"; {call}'],
                          capture_output=True, text=True, timeout=60)


def files(top: Path) -> list[str]:
    return sorted(p.relative_to(top).as_posix() for p in top.rglob("*") if p.is_file())


if BASH is None:
    print("bash not available — skipped")
    sys.exit(0)

print("1. prune_releases: one release stays")
with tempfile.TemporaryDirectory() as t:
    tmp = Path(t)
    rels = tmp / "opt/releases"
    for rel, model in (("1.3.0", "models/reid/osnet.engine"), ("1.3.0", "models/face/yunet.onnx"),
                       ("2.0.0", "models/detection/yolo26m.engine"), ("2.0.0.failed", "edge/VERSION"),
                       ("1.2.0.1", "models/detection/yolo26m.engine"), ("1.2.0.1", "edge/VERSION")):
        f = rels / rel / model
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(rel)
    (tmp / "opt/current.new").mkdir()
    keep = rels / "1.2.0.1"
    cur = tmp / "opt/current"

    def point_current(at: Path) -> bool:
        """/opt/ceravis/current is a symlink; Windows without developer mode
        cannot make one (there these checks are skipped; Linux / CI runs them)."""
        if cur.is_symlink():
            cur.unlink()
        try:
            os.symlink(at, cur, target_is_directory=True)
            return True
        except OSError:
            return False

    if not point_current(rels / "2.0.0"):
        print("  skipped: this system cannot make symlinks (runs on Linux / CI)")
    else:
        r = lib_run(tmp, f'prune_releases "{bp(keep)}"')
        check("current is another release: nothing removed, and says so",
              (rels / "1.3.0").exists() and (rels / "2.0.0").exists() and "older releases kept" in r.stdout,
              r.stdout + r.stderr)
        point_current(keep)
        r = lib_run(tmp, f'prune_releases "{bp(keep)}"')
        check("healthy and in use: only 1.2.0.1 is left (1.3.0 with its ReID + face models, 2.0.0, "
              "a failed build all gone)",
              sorted(p.name for p in rels.iterdir()) == ["1.2.0.1"], str(list(rels.iterdir())) + r.stderr)
        check("...the release in use untouched, its models in place",
              files(keep) == ["edge/VERSION", "models/detection/yolo26m.engine"], str(files(keep)))
        check("...an interrupted switch's leftover removed", not (tmp / "opt/current.new").exists())
        check("...each removal said", r.stdout.count("removed the older release") == 3, r.stdout)
        r = lib_run(tmp, f'prune_releases "{bp(keep)}"')
        check("run again: nothing to do, nothing said", r.returncode == 0 and "removed" not in r.stdout,
              r.stdout + r.stderr)
    r = lib_run(tmp, f'prune_releases "{bp(tmp / "nowhere")}"')
    check("a release that does not exist: nothing removed",
          (rels / "1.2.0.1").exists() and "older releases kept" in r.stdout, r.stdout + r.stderr)

print("\n2. release_app_server: pilot, the release's own")
with tempfile.TemporaryDirectory() as t:
    tmp = Path(t)
    d = tmp / "units/ceravis.service.d"
    d.mkdir(parents=True)
    (d / "app-server.conf").write_text("[Service]\nEnvironment=CERAVIS_API_BASE_URL=https://app.example/ch\n")
    (d / "mixed.conf").write_text("[Service]\nEnvironment=CERAVIS_API_BASE_URL=https://app.example/ch\n"
                                  "Environment=ACCESS_LIVE_TOKEN_SHA256=abc\n")
    (d / "ui-idle.conf").write_text("[Service]\nEnvironment=UI_SESSION_IDLE_MINUTES=15\n")
    r = lib_run(tmp, "release_app_server")
    check("a drop-in that only pointed elsewhere: removed", not (d / "app-server.conf").exists(), r.stdout)
    check("a drop-in with other settings: only that line goes",
          (d / "mixed.conf").read_text() == "[Service]\nEnvironment=ACCESS_LIVE_TOKEN_SHA256=abc\n",
          (d / "mixed.conf").read_text() if (d / "mixed.conf").exists() else "gone")
    check("a drop-in without it: untouched",
          (d / "ui-idle.conf").read_text() == "[Service]\nEnvironment=UI_SESSION_IDLE_MINUTES=15\n")
    did = (tmp / "did.log").read_text() if (tmp / "did.log").exists() else ""
    check("systemd reloaded once", did.count("daemon-reload") == 1, did)
    (tmp / "did.log").unlink(missing_ok=True)
    r = lib_run(tmp, "release_app_server")
    check("run again: nothing to do, no reload", not (tmp / "did.log").exists() and not r.stdout, r.stdout)

print("\n3. the installers")
install, update = read("setup/install.sh"), read("setup/update.sh")
tail = install.split("---- clean-up ----")[1] if "---- clean-up ----" in install else ""
check("install.sh removes older releases only once the new one is healthy",
      "if release_healthy" in tail and tail.index("release_healthy") < tail.index("prune_releases"))
check("install.sh reuses the engines of the release in use (no second build, no duplicate)",
      'REUSE+=(--reuse-from "$PREV_REL/models")' in install)
check("install.sh and update.sh make the release's app server the one used",
      "release_app_server" in install and "release_app_server" in update)
ok_branch = update.split('history ok "$NEW_VERSION"')[1].split("\nfi")[0] if 'history ok "$NEW_VERSION"' in update else ""
check("update.sh prunes only in its healthy branch, never keeps three releases",
      "prune_releases" in ok_branch and "KEEP" not in update)
check("install.sh changes SSH only when developer keys are delivered (--no-ssh-keys = untouched)",
      'if [ -n "$ADMIN_KEYS" ]; then setup_ssh;' in install
      and "\nsetup_ssh\n" not in install.split("stage \"7/9\"")[1].split("stage \"8/9\"")[0])
check("the release's jetson.env names the app server (prod sets pilot at every promotion)",
      "CERAVIS_API_BASE_URL=https://pilot.ceravishealth.in/ch" in read("setup/promote_to_prod.sh"))

print()
if failures:
    print(f"{len(failures)} check(s) FAILED:")
    for f in failures:
        print(f"  - {f}")
    sys.exit(1)
print("All release-cleanup checks passed.")
