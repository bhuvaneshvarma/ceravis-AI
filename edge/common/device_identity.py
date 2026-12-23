from __future__ import annotations

import hashlib
import uuid
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

_SERIAL_FILES = ("/proc/device-tree/serial-number",
                 "/sys/firmware/devicetree/base/serial-number")
_ALPHABET = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
PREFIX = "ceravis"


@dataclass(frozen=True)
class DeviceIdentity:
    code: str
    serial: str
    source: str

    @property
    def name(self) -> str:
        return f"{PREFIX}-{self.code.lower()}"

    @property
    def ssid(self) -> str:
        return f"{PREFIX.upper()}-{self.code}"


def _base32(number: int) -> str:
    out = ""
    while True:
        number, digit = divmod(number, 32)
        out = _ALPHABET[digit] + out
        if not number:
            return out


def code_for(serial: str) -> tuple[str, str]:
    serial = serial.strip()
    if serial.isdigit():
        return _base32(int("1" + serial)), "serial"
    digest = int.from_bytes(hashlib.sha256(serial.encode()).digest()[:7], "big")
    return _base32(digest).rjust(12, "0"), "serial-hash"


def read_serial() -> str:
    for path in _SERIAL_FILES:
        try:
            raw = Path(path).read_bytes().replace(b"\x00", b"").decode().strip()
        except (OSError, UnicodeDecodeError):
            continue
        if raw:
            return raw
    return ""


@lru_cache(maxsize=1)
def identity() -> DeviceIdentity:
    serial = read_serial()
    if serial:
        code, source = code_for(serial)
        return DeviceIdentity(code=code, serial=serial, source=source)
    code, _ = code_for(f"mac:{uuid.getnode():012x}")
    return DeviceIdentity(code=code, serial="", source="mac")


if __name__ == "__main__":
    import json
    import sys
    ident = identity()
    fields = {"code": ident.code, "name": ident.name, "ssid": ident.ssid,
              "serial": ident.serial, "source": ident.source}
    key = sys.argv[1] if len(sys.argv) > 1 else ""
    print(fields[key] if key in fields else json.dumps(fields))
