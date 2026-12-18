#!/usr/bin/env python3
"""
The tunnel's unit and its checks, by what they DO — never by their text.

On 2026-12-14 frpc.service got `chown root:"$$(id -gn %u)"`, and a test that
only looked for that text passed. In a system service systemd resolves %u to
the user running systemd (root), not User=, so every start made the config
root:root and frpc (User=ceravis / ceravis-svc) failed "permission denied" in
a loop from its first restart on (bench, 2026-12-17). These checks run the
lines as systemd 249 would and look at what they change:

1. ExecStartPre, rendered by install_unit for the bench (User=ceravis) and a
   release (User=ceravis-svc), resolved like systemd (specifiers with the
   SYSTEM manager's values, then $$ -> $) and run with stubbed systemctl / id /
   chown / chmod: the config becomes root:<the group of User=> 0640; with no
   user, or one that does not exist, nothing is changed; its "-" prefix means
   a failure never keeps the tunnel down. The same harness, given the old
   line, reproduces root:root - so it would have caught the bug.
2. No unit in the repository that sets User= uses a specifier for the user,
   group, home or shell (%u %U %g %G %h %s): they all mean root in a system
   service.
3. lib.sh tunnel_ready (the installers' check before an older release is
   removed): nothing to check without frpc or with a template config; ok for
   root:<group> 640 that frpc's user can read; refused for root:root, 644 of
   the wrong group, an unreadable file or a unit with no user. No network.
4. release_healthy refuses a release whose app is fine but whose tunnel is
   not; update.sh's check does the same (an older lib.sh without the check is
   judged by the app alone) and puts the config right before switching.

Needs bash (Git Bash on Windows). Run:  python tests/test_frpc_unit.py
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
BASH = shutil.which("bash")
failures: list[str] = []


def check(label: str, ok: bool, detail: str = "") -> None:
    print(f"  {'ok  ' if ok else 'FAIL'}  {label}{('  — ' + detail) if detail and not ok else ''}")
    if not ok:
        failures.append(label)


def posix(p: Path) -> str:
    s = str(p).replace("\\", "/")
    m = re.match(r"^([A-Za-z]):/(.*)", s)
    return f"/{m.group(1).lower()}/{m.group(2)}" if m and os.name == "nt" else s


if not BASH:
    print("bash not available — skipped")
    sys.exit(0)

TMP = Path(tempfile.mkdtemp(prefix="ceravis-frpc-"))
BIN = TMP / "bin"
BIN.mkdir()
LOG = TMP / "calls.log"
CONF = TMP / "frpc.toml"

# Stubs: the device's users and groups, systemd's answers, and a log of every
# change made. FAKE_* env vars set the device's state for one run.
STUBS = {
    "systemctl": r'''#!/bin/sh
case "$*" in
  "show -p User --value frpc.service"|"show -p User --value frpc") printf '%s\n' "$FAKE_USER" ;;
  "cat frpc.service") [ -n "$FAKE_NO_UNIT" ] && exit 1; exit 0 ;;
  *) echo "unexpected: systemctl $*" >&2; exit 9 ;;
esac
''',
    "id": r'''#!/bin/sh
[ "$1" = -gn ] || { echo "unexpected: id $*" >&2; exit 9; }
case "$2" in
  root) echo root ;; ceravis) echo ceravis ;; ceravis-svc) echo ceravis-svc ;;
  *) echo "id: '$2': no such user" >&2; exit 1 ;;
esac
''',
    "chown": '#!/bin/sh\necho "chown $*" >> "$CALLS"\n',
    "chmod": '#!/bin/sh\necho "chmod $*" >> "$CALLS"\n',
    "stat": '#!/bin/sh\necho "$FAKE_STAT"\n',
    "sudo": r'''#!/bin/sh
if [ "$1" = -u ]; then [ -n "$FAKE_UNREADABLE" ] && exit 1; shift 2; fi
exec "$@"
''',
}
for name, body in STUBS.items():
    (BIN / name).write_text(body, newline="\n")
    os.chmod(BIN / name, 0o755)


def run(script: str, **fake) -> tuple[subprocess.CompletedProcess, list[str]]:
    LOG.unlink(missing_ok=True)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("CERAVIS_", "FAKE_"))}
    env.update({"PATH": posix(BIN) + ":" + env.get("PATH", ""), "CALLS": posix(LOG),
                "CERAVIS_LAYOUT_FILE": "/nonexistent", "FRPC_TOML": posix(CONF)})
    env.update({f"FAKE_{k.upper()}": v for k, v in fake.items()})
    r = subprocess.run([BASH, "-c", script], cwd=ROOT, capture_output=True, text=True, env=env)
    calls = LOG.read_text().splitlines() if LOG.exists() else []
    return r, calls


# The values systemd 249 gives these specifiers in a SYSTEM service (man
# systemd.unit, "Specifiers"): the manager's user, whatever User= says.
SYSTEM_SPECIFIERS = {"n": "frpc.service", "N": "frpc", "p": "frpc", "u": "root", "U": "0",
                     "g": "root", "G": "0", "h": "/root", "s": "/bin/sh", "%": "%"}


def resolve(value: str) -> str:
    """An Exec= value as systemd hands it to the program: specifiers, then $$."""
    def spec(m: re.Match) -> str:
        if m.group(1) not in SYSTEM_SPECIFIERS:
            raise ValueError(f"specifier %{m.group(1)} not modelled")
        return SYSTEM_SPECIFIERS[m.group(1)]
    return re.sub(r"%(.)", spec, value).replace("$$", "$")


def prestart(unit_text: str) -> tuple[str, str]:
    """(prefix, the /bin/sh -c script) of the unit's ExecStartPre."""
    m = re.search(r"^ExecStartPre=([-+@:!]*)/bin/sh -c '(.*)'$", unit_text, re.M)
    if not m:
        raise ValueError("no ExecStartPre=/bin/sh -c '…' line")
    return m.group(1), resolve(m.group(2)).replace("/etc/frp/frpc.toml", posix(CONF))


def rendered(user: str) -> str:
    """frpc.service as install_unit writes it for a device whose user is <user>."""
    out = TMP / f"units-{user}"
    out.mkdir(exist_ok=True)
    stub = 'sudo() { if [ "$1" = tee ]; then cat > "$OUT/$(basename "$2")"; else "$@"; fi; }\n'
    env = {k: v for k, v in os.environ.items() if not k.startswith("CERAVIS_")}
    env.update({"OUT": posix(out), "CERAVIS_LAYOUT_FILE": "/nonexistent", "CERAVIS_USER": user})
    subprocess.run([BASH, "-c", stub + "source setup/lib.sh; install_unit cloud/systemd/frpc.service"],
                   cwd=ROOT, capture_output=True, text=True, env=env)
    return (out / "frpc.service").read_text()


SOURCE_UNIT = (ROOT / "cloud/systemd/frpc.service").read_text()

print("\n1. ExecStartPre, as systemd runs it")
for user in ("ceravis", "ceravis-svc"):
    text = rendered(user)
    check(f"install_unit renders User={user}", f"\nUser={user}\n" in text)
    prefix, script = prestart(text)
    r, calls = run(script, user=user)
    check(f"User={user}: the config becomes root:{user} 0640",
          calls == [f"chown root:{user} {posix(CONF)}", f"chmod 0640 {posix(CONF)}"],
          f"rc={r.returncode} calls={calls} err={r.stderr.strip()[:160]}")
prefix, script = prestart(SOURCE_UNIT)
for label, user in (("no User=", ""), ("a user that does not exist", "nobody-here")):
    r, calls = run(script, user=user)
    check(f"{label}: nothing is changed (no root:root, no chmod)", calls == [] and r.returncode != 0,
          f"rc={r.returncode} calls={calls}")
check('"-": a failure here never keeps the tunnel down; "+": it runs as root',
      "-" in prefix and "+" in prefix, prefix)
check("it runs before frpc starts",
      SOURCE_UNIT.index("ExecStartPre=") < SOURCE_UNIT.index("ExecStart=/usr/local/bin/frpc"))
# The same harness on the line of 2026-12-14: it must reproduce the bug.
old = "ExecStartPre=+/bin/sh -c 'chown root:\"$$(id -gn %u)\" /etc/frp/frpc.toml && chmod 0640 /etc/frp/frpc.toml'\nUser=ceravis\n"
_, old_script = prestart(old)
_, calls = run(old_script, user="ceravis")
check("the 12-14 line (%u), run the same way, gives root:root — the harness catches it",
      calls[:1] == [f"chown root:root {posix(CONF)}"], str(calls))

print("\n2. no unit takes the service user from a specifier")
units = sorted([*ROOT.glob("cloud/systemd/*"), *ROOT.glob("edge/infra/systemd/*")])
check("units found", len(units) >= 5, str(len(units)))
for u in units:
    text = u.read_text(encoding="utf-8")
    if not re.search(r"^User=", text, re.M):
        continue
    body = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    bad = sorted(set(re.findall(r"(?<!%)%[uUgGhs]", body)))
    check(f"{u.relative_to(ROOT).as_posix()}: no %u %U %g %G %h %s", not bad, " ".join(bad))

print("\n3. tunnel_ready (before an older release is removed)")
REAL = 'serverAddr = "1.2.3.4"\nlocations = ["/Abc123"]\n'
TEMPLATE = 'serverAddr = "EC2_PUBLIC_IP_OR_DOMAIN"\nlocations = ["/EDGE_ID"]\n'
CASES = [
    ("frpc not installed", REAL, dict(no_unit="1", user="ceravis", stat="root:root 640"), True),
    ("a template config (the unit keeps frpc off)", TEMPLATE, dict(user="ceravis", stat="root:root 640"), True),
    ("root:ceravis 640, readable by ceravis", REAL, dict(user="ceravis", stat="root:ceravis 640"), True),
    ("root:ceravis-svc 640 on a release", REAL, dict(user="ceravis-svc", stat="root:ceravis-svc 640"), True),
    ("root:root 640 (the 12-17 failure)", REAL, dict(user="ceravis", stat="root:root 640"), False),
    ("world-readable 644", REAL, dict(user="ceravis", stat="root:ceravis 644"), False),
    ("the right mode, but frpc's user cannot read it", REAL,
     dict(user="ceravis", stat="root:ceravis 640", unreadable="1"), False),
    ("frpc.service names no user", REAL, dict(user="", stat="root:ceravis 640"), False),
]
for label, content, fake, want in CASES:
    CONF.write_text(content)
    r, _ = run("source setup/lib.sh; tunnel_ready", **fake)
    check(f"{label} -> {'ready' if want else 'refused, with the reason'}",
          (r.returncode == 0) == want and (want or "tunnel:" in r.stdout),
          f"rc={r.returncode} out={r.stdout.strip()[:160]}")

print("\n4. the release checks use it")
(BIN / "curl").write_text('#!/bin/sh\necho \'{"status": "ok", "media_backbone": true}\'\n', newline="\n")
os.chmod(BIN / "curl", 0o755)
CONF.write_text(REAL)
r, _ = run("source setup/lib.sh; release_healthy 5", user="ceravis", stat="root:root 640")
check("release_healthy: app ok but tunnel broken -> not healthy (rollback kept)", r.returncode != 0,
      r.stdout[-160:])
r, _ = run("source setup/lib.sh; release_healthy 5", user="ceravis", stat="root:ceravis 640")
check("release_healthy: app ok and tunnel ready -> healthy", r.returncode == 0, r.stdout[-160:])
upd = (ROOT / "setup/update.sh").read_text(encoding="utf-8")
healthy = re.search(r"^healthy\(\) \{.*?^\}\n", upd, re.S | re.M).group(0)
CHECK_SECS = "CHECK_SECS=5\n"
for label, lib_first, fake, want in (
        ("update.sh: tunnel broken -> not healthy", "source setup/lib.sh\n",
         dict(user="ceravis", stat="root:root 640"), False),
        ("update.sh: tunnel ready -> healthy", "source setup/lib.sh\n",
         dict(user="ceravis", stat="root:ceravis 640"), True),
        ("update.sh: an older lib.sh with no tunnel check -> judged by the app alone", "",
         dict(user="ceravis", stat="root:root 640"), True)):
    r, _ = run(lib_first + CHECK_SECS + healthy + "healthy", **fake)
    check(label, (r.returncode == 0) == want, f"rc={r.returncode} {r.stdout[-120:]}")
i_unit = upd.index('install_unit "$NEW/cloud/systemd/frpc.service"')
check("update.sh puts the config right (frpc_private_config) before switching",
      i_unit < upd.index("frpc_private_config", i_unit) < upd.index('switch_to "$NEW"'))
install = (ROOT / "setup/install.sh").read_text(encoding="utf-8")
check("install.sh removes older releases only when release_healthy (tunnel included)",
      re.search(r"if release_healthy \d+; then\s+prune_releases", install) is not None)

print()
shutil.rmtree(TMP, ignore_errors=True)
if failures:
    print(f"{len(failures)} check(s) FAILED:")
    for f in failures:
        print("  -", f)
    sys.exit(1)
print("All frpc unit checks passed.")
