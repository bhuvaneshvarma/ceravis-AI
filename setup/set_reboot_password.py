#!/usr/bin/env python3
import getpass
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "edge"))

from maintenance import reboot          # noqa: E402


def _hand_to_service(path: Path) -> None:
    if hasattr(os, "geteuid") and os.geteuid() == 0 and path.exists():
        st = path.parent.stat()
        os.chown(path, st.st_uid, st.st_gid)


def main(argv: list[str]) -> int:
    piped, replace = "--stdin" in argv, "--replace" in argv
    if reboot.has_password() and not replace:
        print("A reboot password is already set on this device.")
        if piped or input("Replace it? [y/N] ").strip().lower() not in ("y", "yes"):
            print("Unchanged.")
            return 0

    if piped:
        first = second = sys.stdin.readline().rstrip("\r\n")
    else:
        try:
            first = getpass.getpass("New reboot password: ")
            second = getpass.getpass("Confirm: ")
        except (EOFError, KeyboardInterrupt):
            print("\nAborted.")
            return 1

    if first != second:
        print("Passwords do not match — nothing was changed.")
        return 1

    try:
        reboot.set_password(first)
    except ValueError as exc:
        print(f"Rejected: {exc}")
        return 1
    _hand_to_service(reboot._AUTH_FILE)

    print(f"Reboot password set. Stored as a PBKDF2-SHA256 hash in "
          f"{reboot._AUTH_FILE}")
    if not piped:
        print("\nTest it without rebooting:")
        print("  curl -s localhost:8000/api/v1/system/reboot | python3 -m json.tool")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
