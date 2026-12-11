#!/usr/bin/env python3
"""
Our fleet agent (enroll + heartbeat) is removed from CERAVIS — and stays removed.

Checked:
  1. nothing in the code, setup or tests runs or installs it: no edge/fleet, no
     install_fleet_agent.sh, no ceravis-fleet-agent unit, no FLEET_AGENT_ENABLED;
  2. every path that sets up or updates a device removes a leftover one
     (setup.sh, upgrade.sh, install.sh, update.sh, seal.sh), and update.sh's
     unit list no longer carries it, so a rollback does not bring it back;
  3. lib.sh remove_fleet_agent, run for real (stand-ins for sudo / systemctl):
     removes the unit, its sudoers rule and the FMS enrollment key, KEEPS the
     identity the edge_id came from, says so once, and is silent and harmless
     on a second run or on a device that never had it;
  4. the edge_id hand-over stays (sync_edge_id.sh and its units, set up by
     lib.sh setup_edge_id);
  5. the edge_id the central server's agent delivers is final (owner,
     2026-12-11), run for real: settled once, its units off, never replaced.

    python tests/test_fleet_agent_removed.py
"""
from __future__ import annotations

import os
import pathlib
import re
import shutil
import subprocess
import sys
import tempfile

ROOT = pathlib.Path(__file__).resolve().parents[1]
failures: list[str] = []


def check(label: str, ok: bool, detail: str = "") -> None:
    print(f"  {'ok  ' if ok else 'FAIL'}  {label}{('  — ' + detail) if detail else ''}")
    if not ok:
        failures.append(label)


def read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


print("\n1. nothing runs or installs it")
gone = ["edge/fleet", "setup/install_fleet_agent.sh", "edge/infra/systemd/ceravis-fleet-agent.service"]
check("its code, installer and unit are gone", not any((ROOT / g).exists() for g in gone),
      str([g for g in gone if (ROOT / g).exists()]))
sources = [p for d in ("edge", "setup", "cloud") for p in (ROOT / d).rglob("*")
           if p.is_file() and p.suffix in {".py", ".sh", ".service", ".path", ".timer", ".env", ".html", ".js"}
           and "__pycache__" not in p.parts]
runs = [str(p.relative_to(ROOT)) for p in sources
        if re.search(r"install_fleet_agent|FLEET_AGENT_ENABLED|fleet_agent_enabled|fms_agent|"
                     r"systemctl (restart|start|enable)[^\n]*ceravis-fleet-agent",
                     p.read_text(encoding="utf-8", errors="replace"))]
check("no code, setup script or unit installs, starts or switches it", not runs, str(runs))

print("\n2. every device path removes a leftover one")
for script in ("setup/setup.sh", "setup/upgrade.sh", "setup/install.sh", "setup/update.sh", "setup/seal.sh"):
    check(f"{script} removes it", "remove_fleet_agent" in read(script))
units = re.search(r'UNITS="([^"]*)"', read("setup/update.sh"), re.S).group(1)
check("update.sh's unit list does not carry it (a rollback cannot bring it back)",
      "fleet" not in units and "ceravis-edge-id.path" in units, units)

print("\n3. lib.sh remove_fleet_agent, for real")


def find_bash():
    if os.name != "nt":
        return shutil.which("bash")
    git = shutil.which("git")
    for folder in pathlib.Path(git).resolve().parents if git else ():
        if (folder / "bin" / "bash.exe").exists():
            return str(folder / "bin" / "bash.exe")
    return None


BASH = find_bash()
if BASH is None:
    print("  skipped: needs bash")
else:
    with tempfile.TemporaryDirectory() as scratch:
        tmp = pathlib.Path(scratch)
        sysroot, stubs, log = tmp / "sys", tmp / "stubs", tmp / "did.log"
        for rel, text in (("etc/systemd/system/ceravis-fleet-agent.service", "[Unit]\n"),
                          ("etc/sudoers.d/ceravis-fleet", "rule\n"),
                          ("etc/ceravis-fleet-agent/enroll.env", "FMS_ENROLL_KEY=dummy\n"),
                          ("var/lib/ceravis-fleet-agent/identity.json", '{"edge_id": "EXAMPLE"}\n')):
            (sysroot / rel).parent.mkdir(parents=True, exist_ok=True)
            (sysroot / rel).write_text(text)
        stubs.mkdir()
        # sudo runs the command (so rm really removes inside the scratch root);
        # systemctl only records what it was asked.
        (stubs / "sudo").write_bytes(b'#!/bin/sh\n"$@"\n')
        (stubs / "systemctl").write_bytes(f'#!/bin/sh\necho "systemctl $*" >> "{log.as_posix()}"\n'.encode())
        for s in stubs.iterdir():
            s.chmod(0o755)

        def bash_path(p: pathlib.Path) -> str:
            """A path bash can put in PATH: C:/x is /c/x under Git Bash."""
            s = p.as_posix()
            return f"/{s[0].lower()}{s[2:]}" if os.name == "nt" and s[1:2] == ":" else s

        def run():
            cmd = (f'export PATH="{bash_path(stubs)}:$PATH" CERAVIS_SYS_ROOT="{bash_path(sysroot)}"; '
                   f'CERAVIS_ROOT="{ROOT.as_posix()}"; . "{(ROOT / "setup/lib.sh").as_posix()}"; '
                   'set -euo pipefail; remove_fleet_agent; echo "rc=$?"')
            return subprocess.run([BASH, "-c", cmd], capture_output=True, text=True, timeout=60)

        r = run()
        did = log.read_text() if log.exists() else ""
        check("stopped and disabled, unit removed, daemon reloaded",
              "disable --now ceravis-fleet-agent" in did and "daemon-reload" in did
              and not (sysroot / "etc/systemd/system/ceravis-fleet-agent.service").exists(),
              r.stdout + r.stderr + did)
        check("its sudoers rule and the FMS enrollment key are removed",
              not (sysroot / "etc/sudoers.d/ceravis-fleet").exists()
              and not (sysroot / "etc/ceravis-fleet-agent").exists())
        check("the identity the edge_id came from is KEPT",
              (sysroot / "var/lib/ceravis-fleet-agent/identity.json").exists())
        check("it says so once, and succeeds",
              "Fleet agent: removed" in r.stdout and "rc=0" in r.stdout, r.stdout)
        log.unlink(missing_ok=True)
        r2 = run()
        check("a second run (or a device that never had it): silent, nothing asked of systemd",
              r2.stdout.strip() == "rc=0" and not log.exists(), r2.stdout + r2.stderr)

print("\n4. the edge_id hand-over stays")
lib = read("setup/lib.sh")
check("sync_edge_id.sh and its units are kept; setup_edge_id installs and runs them",
      (ROOT / "setup/sync_edge_id.sh").exists()
      and (ROOT / "edge/infra/systemd/ceravis-edge-id.path").exists()
      and "setup_edge_id()" in lib and "sync_edge_id.sh\" --migrate" in lib)
for script in ("setup/setup.sh", "setup/upgrade.sh", "setup/install.sh"):
    check(f"{script} sets up the edge_id hand-over", "setup_edge_id" in read(script))
check("sync_edge_id.sh never clears a stored edge_id (no rm of the credential)",
      not re.search(r'rm[^\n]*"\$TARGET"', read("setup/sync_edge_id.sh")))

print("\n5. the central server's edge_id is final: settled once, never changed again")
check("install_central_agent.sh marks when the agent starts; update.sh and setup_edge_id "
      "switch the hand-over through edge_id_watch; seal.sh removes both marks",
      'touch "$CENTRAL_AGENT_STARTED"' in read("setup/install_central_agent.sh")
      and "edge_id_watch" in read("setup/update.sh")
      and "systemctl enable" not in read("setup/update.sh").split("edge_id_watch")[0][-400:]
      and '"$EDGE_ID_SETTLED" "$CENTRAL_AGENT_STARTED"' in read("setup/seal.sh"))
if BASH is None:
    print("  skipped: needs bash")
else:
    with tempfile.TemporaryDirectory() as scratch:
        tmp = pathlib.Path(scratch)
        stubs, log = tmp / "stubs", tmp / "did.log"
        cred, ident = tmp / "credstore", tmp / "agent/identity.json"
        settled, started = tmp / "etc/edge_id.settled", tmp / "etc/.central-agent-started"
        for d in (stubs, tmp / "units", tmp / "data", ident.parent):
            d.mkdir(parents=True, exist_ok=True)

        def bash_path(p: pathlib.Path) -> str:
            s = p.as_posix()
            return f"/{s[0].lower()}{s[2:]}" if os.name == "nt" and s[1:2] == ":" else s

        # Root, its lock and root-owned files are the device's; here: stand-ins.
        stub = {"sudo": '"$@"\n', "id": "echo 0\n", "flock": "exit 0\n",
                "systemctl": f'echo "systemctl $*" >> "{log.as_posix()}"\n',
                # only `install -d` is used: folders, without owner or mode
                "install": ('while [ $# -gt 0 ]; do case "$1" in -o|-g|-m) shift 2 ;; -d) shift ;; '
                            '*) mkdir -p "$1"; shift ;; esac; done\n')}
        for name, body in stub.items():
            (stubs / name).write_bytes(("#!/bin/sh\n" + body).encode())
            (stubs / name).chmod(0o755)
        env = (f'export PATH="{bash_path(stubs)}:$PATH" CERAVIS_LAYOUT_FILE=/nonexistent '
               f'CERAVIS_CREDSTORE="{bash_path(cred)}" FMS_IDENTITY_FILE="{bash_path(ident)}" '
               f'CERAVIS_SYNC_LOCK="{bash_path(tmp / "lock")}" CERAVIS_UNIT_DIR="{bash_path(tmp / "units")}" '
               f'CERAVIS_EDGE_ID_SETTLED="{bash_path(settled)}" '
               f'CERAVIS_CENTRAL_AGENT_STARTED="{bash_path(started)}" '
               f'CERAVIS_DATA_DIR="{bash_path(tmp / "data")}" CERAVIS_PYTHON="{pathlib.Path(sys.executable).as_posix()}" '
               f'USER=ceravis; ')

        def sync(*args):
            log.unlink(missing_ok=True)
            r = subprocess.run([BASH, "-c", env + f'bash "{(ROOT / "setup/sync_edge_id.sh").as_posix()}" '
                                + " ".join(args)], capture_output=True, text=True, timeout=60)
            return r, (log.read_text() if log.exists() else "")

        # File times only order the steps: fixed stamps, never the clock.
        T0 = 1_800_000_000

        def identity(eid: str, at: int):
            ident.write_text('{"edge_id": "%s"}' % eid)
            os.utime(ident, (at, at))

        def stored() -> str:
            f = cred / "edge_id"
            return f.read_text() if f.exists() else ""

        identity("oldFleetId1", T0 - 3600)                 # an older agent's identity
        r, did = sync("--migrate")
        check("before the central agent ran: the identity is handed over, NOT settled",
              stored() == "oldFleetId1" and not settled.exists() and "disable" not in did,
              r.stdout + r.stderr + did)
        started.parent.mkdir(parents=True, exist_ok=True)
        started.touch()
        os.utime(started, (T0 - 60, T0 - 60))
        identity("centralEdge42", T0)                   # the central agent writes its own
        r, did = sync()
        check("the central agent's identity: stored, settled, the hand-over units switched off",
              stored() == "centralEdge42" and settled.exists()
              and "disable --now ceravis-edge-id.path" in did
              and "disable ceravis-edge-id.service" in did
              and "try-restart ceravis" in did, r.stdout + r.stderr + did)
        identity("anotherEdge77", T0 + 60)                  # any later identity
        r, did = sync("--migrate")
        check("once settled: a later identity changes nothing, and says so",
              stored() == "centralEdge42" and "settled by the central server" in r.stdout
              and "try-restart" not in did and r.returncode == 0, r.stdout + r.stderr + did)
        log.unlink(missing_ok=True)
        r = subprocess.run([BASH, "-c", env + f'. "{(ROOT / "setup/lib.sh").as_posix()}"; edge_id_watch'],
                           capture_output=True, text=True, timeout=60)
        did = log.read_text() if log.exists() else ""
        check("edge_id_watch (install, update) keeps the units OFF once settled",
              "enable" not in did.replace("disable", "") and "disable --now ceravis-edge-id.path" in did,
              r.stdout + r.stderr + did)
        settled.unlink()
        log.unlink(missing_ok=True)
        subprocess.run([BASH, "-c", env + f'. "{(ROOT / "setup/lib.sh").as_posix()}"; edge_id_watch'],
                       capture_output=True, text=True, timeout=60)
        did = log.read_text() if log.exists() else ""
        check("...and ON while not settled (as before)",
              "enable --now ceravis-edge-id.path" in did and "enable ceravis-edge-id.service" in did, did)

print()
if failures:
    print(f"{len(failures)} check(s) FAILED:")
    for f in failures:
        print(f"  - {f}")
    sys.exit(1)
print("All fleet-agent-removal checks passed.")
