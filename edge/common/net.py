from __future__ import annotations

import ipaddress
import logging
import socket
from dataclasses import dataclass
from pathlib import Path

logger = logging.getLogger("net")

_NOT_UPLINK = ("usb", "rndis", "l4tbr", "docker", "veth", "br-", "virbr", "tun", "tap")


@dataclass(frozen=True)
class WiredUplink:
    cable: bool | None
    iface: str = ""
    ip: str | None = None


def wired_uplink(sys_net: Path = Path("/sys/class/net")) -> WiredUplink:
    if not sys_net.is_dir():
        return WiredUplink(None)
    addrs = {name: socket.inet_ntoa(raw[20:24])
             for name, raw in _linux_ioctl(0x8915).items()}
    found = WiredUplink(False)
    for d in sorted(sys_net.iterdir()):
        name = d.name
        try:
            physical_ether = ((d / "type").read_text().strip() == "1"
                              and (d / "device").exists() and not (d / "wireless").exists())
        except OSError:
            continue
        if not physical_ether or name.startswith(_NOT_UPLINK):
            continue
        try:
            plugged = (d / "carrier").read_text().strip() == "1"
        except OSError:
            plugged = False
        port = WiredUplink(plugged, name, addrs.get(name) if plugged else None)
        if port.ip:
            return port
        if plugged or not found.iface:
            found = port
    return found


def default_gateway(route_table: Path = Path("/proc/net/route")) -> str | None:
    try:
        rows = route_table.read_text().splitlines()[1:]
    except OSError:
        return None
    for row in rows:
        f = row.split()
        if len(f) > 3 and f[1] == "00000000" and int(f[3], 16) & 0x2:
            return socket.inet_ntoa(bytes.fromhex(f[2])[::-1])
    return None


def link_speed_mbps(iface: str, sys_net: Path = Path("/sys/class/net")) -> int | None:
    if not iface:
        return None
    try:
        speed = int((sys_net / iface / "speed").read_text().strip())
    except (OSError, ValueError):
        return None
    return speed if speed > 0 else None


def lan_ip() -> str | None:
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return None


def home_ipv4s(skip: tuple[str, ...] = ()) -> list[str]:
    addrs = {name: socket.inet_ntoa(raw[20:24])
             for name, raw in _linux_ioctl(0x8915).items()}
    if not addrs:
        ip = lan_ip()
        return [ip] if ip and ip not in skip else []
    return sorted({ip for name, ip in addrs.items()
                   if name != "lo" and not name.startswith(_NOT_UPLINK)
                   and ip not in skip and not ip.startswith("169.254.")}, key=_ip_sort_key)


def _ip_sort_key(ip: str) -> bytes:
    try:
        return socket.inet_aton(ip)
    except OSError:
        return b"\xff\xff\xff\xff"


def local_ipv4s() -> list[str]:
    ips: set[str] = set()

    primary = lan_ip()
    if primary:
        ips.add(primary)

    try:
        for res in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(res[4][0])
    except OSError:
        pass

    ips |= _linux_iface_ipv4s()

    usable = [a for a in ips if not a.startswith("127.")]
    return sorted(usable, key=_ip_sort_key)


def local_ipv4_networks() -> list[ipaddress.IPv4Network]:
    masks = _linux_iface_prefixes()
    nets: dict[str, ipaddress.IPv4Network] = {}
    for ip in local_ipv4s():
        if ip.startswith("169.254."):
            continue
        prefix = masks.get(ip, 24)
        if prefix < 24:
            prefix = 24
        try:
            net = ipaddress.ip_network(f"{ip}/{prefix}", strict=False)
        except ValueError:
            continue
        nets[str(net)] = net
    return list(nets.values())


def _linux_ioctl(request: int) -> dict[str, bytes]:
    try:
        import fcntl
        import struct
    except ImportError:
        return {}
    if not hasattr(socket, "if_nameindex"):
        return {}
    out: dict[str, bytes] = {}
    try:
        names = [n for _idx, n in socket.if_nameindex()]
    except OSError:
        return {}
    for name in names:
        try:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            ifreq = struct.pack("256s", name.encode()[:15])
            out[name] = fcntl.ioctl(s.fileno(), request, ifreq)
            s.close()
        except OSError:
            pass
    return out


def _linux_iface_ipv4s() -> set[str]:
    SIOCGIFADDR = 0x8915
    ips: set[str] = set()
    for raw in _linux_ioctl(SIOCGIFADDR).values():
        ips.add(socket.inet_ntoa(raw[20:24]))
    return ips


def _linux_iface_prefixes() -> dict[str, int]:
    SIOCGIFADDR = 0x8915
    SIOCGIFNETMASK = 0x891B
    addrs = _linux_ioctl(SIOCGIFADDR)
    masks = _linux_ioctl(SIOCGIFNETMASK)
    out: dict[str, int] = {}
    for name, raw in addrs.items():
        ip = socket.inet_ntoa(raw[20:24])
        mraw = masks.get(name)
        if mraw is None:
            continue
        mask = socket.inet_ntoa(mraw[20:24])
        try:
            out[ip] = ipaddress.IPv4Network(f"0.0.0.0/{mask}").prefixlen
        except ValueError:
            pass
    return out
