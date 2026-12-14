"""
setup/tune_swap.sh — swap in two tiers, run for real in bash against a stand-in
system (fstab, /proc/swaps, /sys/block, /proc/sys/vm in a temporary folder;
swapon, mkswap, fallocate, systemctl and the disk tools stubbed). Nothing on
the machine running the test is touched.

1. a device on an NVMe: NVIDIA's zram kept, a file made at priority 1 (zram's
   is 5: zram first), its fstab line written once, fstab kept whole and backed
   up, vm.page-cluster 0 set now and at every boot
2. run again: nothing made or changed a second time
3. never on an SD card / eMMC or a spinning disk, never beside another swap,
   never over a file it did not make, never on a full disk or a non-ext4 file
   system — zram alone then
4. a run cut short (fstab line written, no file) is finished next time; a file
   the kernel refuses is written out in full; zram switched off or missing
5. --dry-run changes nothing and needs no root; apply without root is refused
6. --undo puts fstab and the kernel back; SWAP_FILE_MB=0 removes the file;
   --wipe writes the file over with zeros for a master image
7. tune_os.sh runs it (step 8), seal.sh empties it, check_jetson.sh reports it

Needs bash (Git Bash on Windows). Run:  python tests/test_tune_swap.py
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
SCRIPT = ROOT / "setup/tune_swap.sh"
failures: list[str] = []


def check(label: str, ok: bool, detail: str = "") -> None:
    print(f"  {'ok  ' if ok else 'FAIL'}  {label}{('  — ' + detail) if detail else ''}")
    if not ok:
        failures.append(label)


def posix(p: Path) -> str:
    """A path bash on this OS understands (Git Bash: /c/Users/...)."""
    s = str(p).replace("\\", "/")
    m = re.match(r"^([A-Za-z]):/(.*)", s)
    return f"/{m.group(1).lower()}/{m.group(2)}" if m and os.name == "nt" else s


if not BASH:
    print("bash not available — skipped")
    sys.exit(0)

ZRAM = ("Filename\t\t\t\tType\t\tSize\t\tUsed\t\tPriority\n"
        "/dev/zram0                              partition\t649164\t\t113940\t\t5\n"
        "/dev/zram1                              partition\t649164\t\t114552\t\t5\n")
FSTAB0 = "UUID=abc / ext4 defaults 0 1"          # no newline at the end, on purpose

# The stand-in system: every command the script changes the system with is a
# function that writes what it was asked into calls.log (and updates the
# stand-in /proc/swaps the way the kernel would).
STUBS = r'''
id() { echo "${UID_IS:-0}"; }
systemctl() {
    case "$1" in
        list-unit-files) [ "${NO_NVZRAM:-0}" = 1 ] || echo "nvzramconfig.service enabled enabled" ;;
        is-enabled) [ "${NO_NVZRAM:-0}" = 1 ] && return 1
                    echo "${NVZ_STATE:-enabled}"; [ "${NVZ_STATE:-enabled}" = enabled ] ;;
        *) echo "systemctl $*" >> "$LOG" ;;
    esac
}
findmnt() { case "$*" in *FSTYPE*) echo "${FS:-ext4}" ;; *) echo "${SRC:-/dev/nvme0n1p1}" ;; esac; }
lsblk() { echo "${PK:-nvme0n1}"; }
df() { printf 'Filesystem 1024-blocks Used Available Capacity Mounted on\n%s 244000000 60000000 %s 26%% /\n' \
           "${SRC:-/dev/nvme0n1p1}" "${AVAIL_KB:-170000000}"; }
# The file's size is recorded beside it, not written (a 16 GB stand-in on a
# file system without sparse files would be 16 GB of disk): stat reads it back.
fallocate() { echo "fallocate $*" >> "$LOG"; : > "$3"; echo $(( ${2%M} * 1024 * 1024 )) > "$3.size"; }
dd() { echo "dd $*" >> "$LOG"; local a of=""; for a in "$@"; do case "$a" in of=*) of="${a#of=}" ;; esac; done
       : > "$of"; echo $(( SWAP_FILE_MB * 1024 * 1024 )) > "$of.size"; }
stat() { if [ "$1" = -c ] && [ -f "$3.size" ]; then cat "$3.size"; else command stat "$@"; fi; }
mkswap() { echo "mkswap $*" >> "$LOG"; }
swapon() { echo "swapon $*" >> "$LOG"
           if [ "${SWAPON_FAILS:-0}" = 1 ]; then SWAPON_FAILS=0; return 1; fi
           local f="${@: -1}"
           printf '%s file %s 0 %s\n' "$f" "$(( $(stat -c %s "$f") / 1024 ))" "$2" >> "$PROC_SWAPS"; }
swapoff() { echo "swapoff $*" >> "$LOG"; [ "${SWAPOFF_FAILS:-0}" = 1 ] && return 1; grep -vF "$1 " "$PROC_SWAPS" > "$PROC_SWAPS.t" || true
            cat "$PROC_SWAPS.t" > "$PROC_SWAPS"; }
sysctl() { echo "sysctl $*" >> "$LOG"; local a="$*"; case "$a" in *page-cluster=*) echo "${a##*=}" > "$PROC_VM/page-cluster" ;; esac; }
'''


class Box:
    """One stand-in device: its files, and runs of the script against them."""

    def __init__(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="ceravis-swap-"))
        (self.dir / "swaps").write_text(ZRAM, newline="\n")
        (self.dir / "fstab").write_text(FSTAB0, newline="\n")
        for disk, rot in (("sda", "1"), ("sdb", "0")):
            q = self.dir / "sys" / disk / "queue"
            q.mkdir(parents=True)
            (q / "rotational").write_text(rot)
        (self.dir / "sys" / "zram0").mkdir()
        (self.dir / "vm").mkdir()
        (self.dir / "vm" / "page-cluster").write_text("3\n")
        (self.dir / "vm" / "swappiness").write_text("60\n")
        (self.dir / "calls.log").write_text("")

    def run(self, args: str = "", **env) -> subprocess.CompletedProcess:
        d = posix(self.dir)
        base = {"SWAP_FILE": f"{d}/swapfile", "SWAP_FILE_MB": "1", "KEEP_FREE_GB": "1",
                "FSTAB": f"{d}/fstab", "PROC_SWAPS": f"{d}/swaps", "PROC_VM": f"{d}/vm",
                "SYS_BLOCK": f"{d}/sys", "SYSCTL_FILE": f"{d}/90-ceravis-swap.conf",
                "LOG": f"{d}/calls.log"}
        script = STUBS + f'source "{posix(SCRIPT)}"\nmain {args}\n'
        r = subprocess.run([BASH, "-c", script], cwd=ROOT, capture_output=True, text=True,
                           env={**os.environ, **base, **{k: str(v) for k, v in env.items()}})
        return r

    def text(self, name: str) -> str:
        p = self.dir / name
        return p.read_text() if p.exists() else ""

    def calls(self) -> list[str]:
        return self.text("calls.log").splitlines()

    def clear_calls(self) -> None:
        (self.dir / "calls.log").write_text("")

    def size(self) -> int:
        """The stand-in swap file's size, as the stubs recorded it."""
        f = self.dir / "swapfile.size"
        return int(f.read_text()) if f.exists() else -1

    @property
    def swapfile(self) -> Path:
        return self.dir / "swapfile"

    def active(self) -> list[str]:
        return [ln.split()[0] + " prio " + ln.split()[-1]
                for ln in self.text("swaps").splitlines()[1:] if ln.strip()]


boxes: list[Box] = []


def box() -> Box:
    b = Box()
    boxes.append(b)
    return b


try:
    print("\n1. a device on an NVMe")
    b = box()
    r = b.run()
    out = r.stdout
    calls = b.calls()
    fstab = b.text("fstab")
    sf = posix(b.swapfile)
    line = f"{sf} none swap sw,pri=1,nofail 0 0"
    check("the run succeeds", r.returncode == 0, r.stderr[-300:])
    check("NVIDIA's zram is left as it is (enabled, on, not restarted)",
          "on: 1267 MB, priority 5" in out
          and not any(c.startswith("systemctl") for c in calls), out[:300])
    check("the file is made (fallocate), set up as swap and switched on at priority 1",
          f"fallocate -l 1M {sf}" in calls and f"mkswap -L ceravis-swap {sf}" in calls
          and f"swapon -p 1 {sf}" in calls, "; ".join(calls))
    check("…below zram's priority 5, so zram is always used first",
          b.active() == ["/dev/zram0 prio 5", "/dev/zram1 prio 5", f"{sf} prio 1"], str(b.active()))
    check("its fstab line is written once, with nofail (a boot never waits on it)",
          fstab.count(line) == 1 and "# CERAVIS: swap backstop" in fstab, fstab)
    check("fstab's own line is kept whole (it had no newline at its end)",
          fstab.startswith(FSTAB0 + "\n# CERAVIS"), repr(fstab[:80]))
    check("fstab is backed up once, as it was", b.text("fstab.before-ceravis") == FSTAB0)
    # Windows has no file modes to read back: the script's own line is checked.
    check("the file is root-only (mode 600)", 'chmod 600 "$SWAP_FILE"' in SCRIPT.read_text(encoding="utf-8"))
    check("vm.page-cluster 0: set now and kept at every boot",
          "sysctl -q -w vm.page-cluster=0" in calls
          and "vm.page-cluster = 0" in b.text("90-ceravis-swap.conf"), b.text("90-ceravis-swap.conf"))
    check("swappiness is not touched", not any("swappiness" in c for c in calls))
    check("it ends by showing what is set now",
          "== swap now ==" in out and f"tier 2  file on disk:   {sf}, 1 MB, 0 MB used, priority 1" in out,
          out[-400:])

    print("\n2. run again")
    b.clear_calls()
    r = b.run()
    check("nothing is made, switched or set a second time",
          r.returncode == 0 and b.calls() == [], "; ".join(b.calls()) + r.stderr[-200:])
    check("…and says it is on already", "on already:" in r.stdout and "kept at every boot by" in r.stdout)
    check("…fstab still holds its line once", b.text("fstab").count(line) == 1)

    print("\n3. where it is never made")
    for label, env in (("an SD card / eMMC", {"SRC": "/dev/mmcblk0p1", "PK": "mmcblk0"}),
                       ("a spinning disk", {"SRC": "/dev/sda1", "PK": "sda"})):
        b = box()
        r = b.run(**env)
        check(f"{label}: no file, fstab untouched — zram alone",
              r.returncode == 0 and not b.swapfile.exists() and b.text("fstab") == FSTAB0
              and "not made:" in r.stdout and "not an SSD" in r.stdout, r.stdout[-300:] + r.stderr[-200:])
    b = box()
    r = b.run(SRC="/dev/sdb1", PK="sdb")
    check("a SATA SSD: made", r.returncode == 0 and b.swapfile.exists(), r.stdout[-200:])
    b = box()
    with open(b.dir / "swaps", "a", newline="\n") as f:
        f.write("/swap.img                               file\t2097148\t\t0\t\t-2\n")
    r = b.run()
    check("another swap already on: left as it is, no second one",
          "another swap is already set up here (/swap.img)" in r.stdout and not b.swapfile.exists()
          and b.text("fstab") == FSTAB0, r.stdout[-300:])
    b = box()
    (b.dir / "fstab").write_text(FSTAB0 + "\n/swap.img none swap sw 0 0\n", newline="\n")
    r = b.run()
    check("another swap set up in fstab (not on now): left too",
          "(/swap.img)" in r.stdout and not b.swapfile.exists(), r.stdout[-300:])
    b = box()
    b.swapfile.write_bytes(b"someone else's")
    r = b.run()
    check("a file at that path it did not make: left as it is",
          "did not make it" in r.stdout and b.swapfile.read_bytes() == b"someone else's"
          and b.text("fstab") == FSTAB0, r.stdout[-300:])
    b = box()
    r = b.run(AVAIL_KB=1000)
    check("not enough room left for recordings: not made",
          "not made: 0 GB free" in r.stdout and not b.swapfile.exists(), r.stdout[-300:])
    # The owner's size (2026-12-14): 16 GB, smaller on a short disk, never under 10 GB.
    gb = 1024 * 1024
    size = {"SWAP_FILE_MB": 16384, "SWAP_MIN_MB": 10240, "KEEP_FREE_GB": 20}
    b = box()
    r = b.run(AVAIL_KB=200 * gb, **size)
    check("plenty of room: 16 GB",
          r.returncode == 0 and b.size() == 16384 * 1024 * 1024, r.stdout[-300:])
    r = b.run(AVAIL_KB=200 * gb, **size)
    check("…run again: on already, not made a second time", "on already:" in r.stdout, r.stdout[-300:])
    b = box()
    r = b.run(AVAIL_KB=32 * gb + 500, **size)
    check("a short disk: whole GB that fit with 20 GB left (12 GB)",
          "the disk is short: 12288 MB" in r.stdout
          and b.size() == 12288 * 1024 * 1024, r.stdout[-300:])
    r = b.run(AVAIL_KB=20 * gb + 500, **size)
    check("…its own space counts as free next time: kept at 12 GB, not shrunk",
          "on already: " in r.stdout and b.size() == 12288 * 1024 * 1024, r.stdout[-300:])
    b = box()
    r = b.run(AVAIL_KB=25 * gb, **size)
    check("under the 10 GB floor: not made, zram alone",
          "at least 10240 MB is needed" in r.stdout and not b.swapfile.exists(), r.stdout[-300:])
    b = box()
    b.run(AVAIL_KB=200 * gb, SWAP_FILE_MB=4096)
    b.clear_calls()
    r = b.run(AVAIL_KB=200 * gb, SWAPOFF_FAILS=1, **size)
    check("an older 4 GB file in use and memory too tight: kept, the run still succeeds",
          r.returncode == 0 and "kept as it is for now" in r.stdout
          and b.size() == 4096 * 1024 * 1024, r.stdout[-300:])
    r = b.run(AVAIL_KB=200 * gb, **size)
    check("…the next run grows it to 16 GB",
          r.returncode == 0 and b.size() == 16384 * 1024 * 1024, r.stdout[-300:])
    b = box()
    r = b.run(FS="btrfs")
    check("a file system other than ext4: not made",
          "not ext4" in r.stdout and not b.swapfile.exists(), r.stdout[-300:])

    print("\n4. a run cut short, a refused file, zram off or missing")
    b = box()
    b.run()
    b.swapfile.unlink()
    (b.dir / "swaps").write_text(ZRAM, newline="\n")
    b.clear_calls()
    r = b.run()
    check("fstab line there, file gone: the file is made again, the line not repeated",
          r.returncode == 0 and b.swapfile.exists() and any(c.startswith("fallocate") for c in b.calls())
          and b.text("fstab").count(f"{posix(b.swapfile)} none swap") == 1, "; ".join(b.calls()))
    b = box()
    r = b.run(SWAPON_FAILS=1)
    sf = posix(b.swapfile)
    check("the kernel refuses the quick file: written out in full (dd), then on",
          r.returncode == 0 and "written out in full" in r.stdout
          and any(c.startswith("dd ") and f"of={sf}" in c for c in b.calls())
          and b.calls().count(f"swapon -p 1 {sf}") == 2 and f"{sf} prio 1" in b.active(),
          "; ".join(b.calls()) + r.stderr[-200:])
    b = box()
    r = b.run(NVZ_STATE="disabled")
    check("zram's service switched off: enabled again",
          "systemctl -q enable nvzramconfig" in b.calls(), "; ".join(b.calls()))
    b = box()
    (b.dir / "swaps").write_text(ZRAM.splitlines(True)[0], newline="\n")
    shutil.rmtree(b.dir / "sys" / "zram0")
    r = b.run()
    check("zram not set up at all: started", "systemctl start nvzramconfig" in b.calls(),
          "; ".join(b.calls()))
    b = box()
    (b.dir / "swaps").write_text(ZRAM.splitlines(True)[0], newline="\n")
    r = b.run(NO_NVZRAM=1)
    check("an image without NVIDIA's zram: said plainly, and the file still made",
          "WARNING: this image has no nvzramconfig" in r.stdout and b.swapfile.exists(), r.stdout[:300])

    print("\n5. --dry-run, and root")
    b = box()
    r = b.run("--dry-run", UID_IS=1000)
    check("--dry-run needs no root and changes nothing",
          r.returncode == 0 and b.calls() == [] and b.text("fstab") == FSTAB0
          and not b.swapfile.exists() and not (b.dir / "90-ceravis-swap.conf").exists(),
          "; ".join(b.calls()) + r.stderr[-200:])
    check("…and says what apply would do",
          "nothing is changed" in r.stdout and "would add to" in r.stdout
          and "would run: swapon -p 1" in r.stdout and "would write" in r.stdout, r.stdout[-500:])
    b = box()
    r = b.run(UID_IS=1000)
    check("apply without root: refused, nothing changed",
          r.returncode == 1 and "run as root" in r.stderr and b.calls() == [], r.stderr[-200:])
    r = b.run("--status", UID_IS=1000)
    check("--status needs no root", r.returncode == 0 and "tier 1  zram in RAM:    1267 MB, 223 MB used, "
          "2 devices, priority 5 (nvzramconfig: enabled)" in r.stdout, r.stdout + r.stderr[-200:])

    print("\n6. --undo, SWAP_FILE_MB=0, --wipe")
    b = box()
    b.run()
    b.clear_calls()
    sf = posix(b.swapfile)
    r = b.run("--undo")
    check("--undo: the file off and deleted, fstab as it was, page-cluster back to 3",
          r.returncode == 0 and f"swapoff {sf}" in b.calls() and not b.swapfile.exists()
          and b.text("fstab").rstrip("\n") == FSTAB0
          and not (b.dir / "90-ceravis-swap.conf").exists()
          and "sysctl -q -w vm.page-cluster=3" in b.calls(), "; ".join(b.calls()) + repr(b.text("fstab")))
    check("…NVIDIA's zram stays", b.active() == ["/dev/zram0 prio 5", "/dev/zram1 prio 5"], str(b.active()))
    b = box()
    b.run()
    r = b.run(SWAP_FILE_MB=0)
    check("SWAP_FILE_MB=0: the file this script made is removed",
          r.returncode == 0 and not b.swapfile.exists() and "swap none" not in b.text("fstab"),
          r.stdout[-300:])
    b = box()
    b.run()
    b.clear_calls()
    sf = posix(b.swapfile)
    r = b.run("--wipe")
    check("--wipe: off, every byte written as zero (dd, never a quick allocation), made again",
          r.returncode == 0 and b.calls()[:1] == [f"swapoff {sf}"]
          and any(c.startswith("dd if=/dev/zero") and f"of={sf}" in c for c in b.calls())
          and not any(c.startswith("fallocate") for c in b.calls())
          and f"mkswap -L ceravis-swap {sf}" in b.calls(), "; ".join(b.calls()))
    check("…left off (the image is captured next) with its fstab line, so copies switch it on",
          f"{sf} prio 1" not in b.active() and b.text("fstab").count(f"{sf} none swap") == 1)
    b = box()
    r = b.run("--wipe")
    check("--wipe with no file of ours: nothing to empty",
          r.returncode == 0 and b.calls() == [] and "nothing to empty" in r.stdout, r.stdout)

    print("\n7. the scripts that use it")
    tune = (ROOT / "setup/tune_os.sh").read_text(encoding="utf-8")
    step = tune[tune.index("== [8/8]"):]
    check("tune_os.sh runs it as step 8, and a failure never stops an install",
          "tune_swap.sh\"" in step and "|| echo" in step and "== [7/8]" in tune and "/7]" not in tune)
    seal = (ROOT / "setup/seal.sh").read_text(encoding="utf-8")
    check("seal.sh empties the file before the image is captured",
          'tune_swap.sh" --wipe' in seal
          and seal.index("tune_swap.sh") < seal.index("Sealed. Power off"))
    doctor = (ROOT / "setup/check_jetson.sh").read_text(encoding="utf-8")
    check("check_jetson.sh reports zram, the file and page-cluster",
          "zram" in doctor and "tune_swap.sh" in doctor and "disk swap backstop" in doctor and "page-cluster" in doctor)
    src = SCRIPT.read_text(encoding="utf-8")
    check("the file's priority is below zram's in the script itself",
          int(re.search(r"^FILE_PRIO=(\d+)", src, re.M).group(1))
          < int(re.search(r"^ZRAM_PRIO=(\d+)", src, re.M).group(1)))
finally:
    for b in boxes:
        shutil.rmtree(b.dir, ignore_errors=True)

print()
if failures:
    print(f"FAILED: {len(failures)}")
    for f in failures:
        print("  -", f)
    sys.exit(1)
print("all passed")
