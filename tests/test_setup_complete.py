import io
import pathlib
import re
import sys


ROOT = pathlib.Path(__file__).resolve().parents[1]
SETUP = ROOT / "setup" / "setup.sh"

failures: list[str] = []


def check(label: str, ok: bool, detail: str = "") -> None:
    print(f"  {'ok  ' if ok else 'FAIL'}  {label}{('  — ' + detail) if detail else ''}")
    if not ok:
        failures.append(label)


src = io.open(SETUP, encoding="utf-8").read()


print("\n1. every bring-up stage is invoked")
REQUIRED = [
    ("runtime deps",        "install_native.sh"),
    ("media backbone",      "install_mediamtx.sh"),
    ("every TRT engine",    "export_engines.sh"),
    ("fleet tunnel + helper", "install_frpc.sh"),
    ("app service",         "install_service.sh"),
    ("nightly reboot timer", "install_reboot_timer.sh"),
    ("verification gate",   "check_jetson.sh"),
]
for label, script in REQUIRED:
    check(f"{label} ({script})", script in src)


print("\n2. the scripts it calls actually exist")
for _label, script in REQUIRED:
    hits = list(ROOT.rglob(script))
    check(f"{script} present in the repo", bool(hits),
          hits[0].relative_to(ROOT).as_posix() if hits else "MISSING")


print("\n3. the tunnel installer wires the privileged edge_id helper")
frpc = ROOT / "cloud" / "install_frpc.sh"
check("cloud/install_frpc.sh exists", frpc.exists())
if frpc.exists():
    f = io.open(frpc, encoding="utf-8").read()
    check("installs ceravis-apply-edge-id", "ceravis-apply-edge-id" in f)
    check("grants it a NOPASSWD sudoers rule",
          "NOPASSWD" in f and ("sudoers.d" in f or "install_sudoers ceravis-frpc" in f))


print("\n4. setup is re-runnable")
check("aborts on first error", "set -euo pipefail" in src)
check("reboot password never blocks a non-interactive run",
      "-t 0" in src, "must test for a terminal before prompting")


print("\n5. edge_id application is VERIFIED, not just attempted")
prov = io.open(ROOT / "edge/integration/edge_provision.py", encoding="utf-8").read()
check("tunnel_status() reads frpc.toml back", "def tunnel_status" in prov
      and "frpc.toml" in prov)
check("the apply path retries and verifies",
      "def apply_edge_id_verified" in prov)
main_py = io.open(ROOT / "edge/main.py", encoding="utf-8").read()
check("boot self-heal uses the verified path",
      "apply_edge_id_verified" in main_py)
acct = io.open(ROOT / "edge/api/account_routes.py", encoding="utf-8").read()
check("verification does NOT write the tracked env file",
      "set_env_value" not in acct)
check("and schedules the tunnel apply", "apply_edge_id_async" in acct)
sysr = io.open(ROOT / "edge/api/system_routes.py", encoding="utf-8").read()
check("status surfaces whether the tunnel is really keyed",
      '"tunnel"' in sysr and "_tunnel_status" in sysr)


print("\n6. hotspot: the AP the cameras join, not a server")
HOT = io.open(ROOT / "setup/install_hotspot.sh", encoding="utf-8").read()
check("resolves the service user via SUDO_USER",
      'SVC_USER="$CERAVIS_USER"' in HOT and "/lib.sh" in HOT
      and 'CERAVIS_USER="${CERAVIS_USER:-${SUDO_USER:-' in io.open(ROOT / "setup/lib.sh", encoding="utf-8").read())
check("refuses rather than writing a root rule",
      'if [ "$SVC_USER" = "root" ]' in HOT)
check("verifies the rights landed, not just the file",
      'sudo -u "$SVC_USER" nmcli' in HOT)
check("setup runs it", "install_hotspot.sh" in src)

DOC = io.open(ROOT / "setup/check_jetson.sh", encoding="utf-8").read()
check("the doctor checks the hotspot", "hotspot" in DOC)
check("the doctor checks the tunnel is really keyed", "frpc routes" in DOC)


print("\n7. a missing file must not brick the service")
for unit in ("ceravis.service", "ceravis-reboot.service"):
    u = io.open(ROOT / "edge/infra/systemd" / unit, encoding="utf-8").read()
    envlines = [l.strip() for l in u.splitlines()
                if l.strip().startswith("EnvironmentFile=")]
    check(f"{unit} has an EnvironmentFile", bool(envlines), str(envlines))
    check(f"{unit} tolerates it missing ('-' on the value: EnvironmentFile=-/…)",
          all(l.startswith("EnvironmentFile=-/") for l in envlines), str(envlines))
    check(f"{unit} has NO broken '-EnvironmentFile=' key",
          not any(l.strip().startswith("-EnvironmentFile=") for l in u.splitlines()))
    users = [l.split("=", 1)[1].strip() for l in u.splitlines()
             if l.strip().startswith("User=")]
    check(f"{unit} does NOT run as root (needs the service account's --user deps)",
          users and all(usr != "root" for usr in users), str(users))


if failures:
    print(f"\n{len(failures)} FAILED: " + "; ".join(failures))
    sys.exit(1)
print("\nAll setup-completeness checks passed.")
