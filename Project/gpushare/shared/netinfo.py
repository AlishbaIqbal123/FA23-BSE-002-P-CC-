"""Adapter analysis shared by discovery and tools/netsetup.py.

Works on Windows (PowerShell Get-NetAdapter / Get-NetIPAddress) and falls back
to a plain-socket view elsewhere.
"""

from __future__ import annotations

import ipaddress
import json
import os
import socket
import subprocess
from dataclasses import asdict, dataclass, field

from .constants import VIRTUAL_ADAPTER_HINTS

import time as _time

_NO_WINDOW = 0x08000000 if os.name == "nt" else 0
_ADAPTER_CACHE: tuple[float, list["Adapter"]] | None = None


@dataclass
class Adapter:
    name: str
    description: str = ""
    status: str = "Unknown"
    mac: str = ""
    speed: str = ""
    ipv4: list[str] = field(default_factory=list)
    prefix: list[int] = field(default_factory=list)
    dhcp: bool | None = None
    virtual: bool = False
    link_local_only: bool = False
    kind: str = "other"  # ethernet | wifi | other

    def to_dict(self) -> dict:
        return asdict(self)


def _ps_json(script: str, timeout: float = 3.0):
    try:
        proc = subprocess.run(
            ["powershell", "-NoProfile", "-NonInteractive", "-Command", script],
            capture_output=True, text=True, timeout=timeout, creationflags=_NO_WINDOW,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    out = (proc.stdout or "").strip()
    if proc.returncode != 0 or not out:
        return None
    try:
        data = json.loads(out)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, list) else [data]


def _is_virtual(name: str, desc: str) -> bool:
    text = f"{name} {desc}".lower()
    return any(h in text for h in VIRTUAL_ADAPTER_HINTS)


def _kind(name: str, desc: str) -> str:
    text = f"{name} {desc}".lower()
    if any(k in text for k in ("wi-fi", "wifi", "wireless", "wlan", "802.11")):
        return "wifi"
    if any(k in text for k in ("ethernet", "gbe", "realtek pcie", "intel(r) ethernet", "lan")):
        return "ethernet"
    return "other"


def list_adapters(use_cache: bool = True) -> list[Adapter]:
    """Enumerate adapters with IPv4, DHCP state and a virtual/physical verdict."""
    global _ADAPTER_CACHE
    now = _time.monotonic()
    if use_cache and _ADAPTER_CACHE and (now - _ADAPTER_CACHE[0]) < 5.0:
        return _ADAPTER_CACHE[1]
    if os.name != "nt":
        res = _fallback_adapters()
        _ADAPTER_CACHE = (now, res)
        return res

    adapters = _ps_json(
        "Get-NetAdapter | Select-Object Name,InterfaceDescription,Status,MacAddress,LinkSpeed "
        "| ConvertTo-Json -Compress"
    )
    addrs = _ps_json(
        "Get-NetIPAddress -AddressFamily IPv4 | Select-Object InterfaceAlias,IPAddress,PrefixLength "
        "| ConvertTo-Json -Compress"
    )
    ifaces = _ps_json(
        "Get-NetIPInterface -AddressFamily IPv4 | Select-Object InterfaceAlias,Dhcp "
        "| ConvertTo-Json -Compress"
    )
    if adapters is None:
        return _fallback_adapters()

    by_name: dict[str, Adapter] = {}
    for a in adapters:
        name = a.get("Name", "")
        desc = a.get("InterfaceDescription", "") or ""
        by_name[name] = Adapter(
            name=name,
            description=desc,
            status=str(a.get("Status", "Unknown")),
            mac=a.get("MacAddress", "") or "",
            speed=str(a.get("LinkSpeed", "") or ""),
            virtual=_is_virtual(name, desc),
            kind=_kind(name, desc),
        )
    for row in addrs or []:
        ad = by_name.get(row.get("InterfaceAlias", ""))
        if ad:
            ad.ipv4.append(row.get("IPAddress", ""))
            ad.prefix.append(int(row.get("PrefixLength", 0) or 0))
    for row in ifaces or []:
        ad = by_name.get(row.get("InterfaceAlias", ""))
        if ad:
            dhcp = row.get("Dhcp")
            ad.dhcp = (str(dhcp).lower() in ("enabled", "1", "true"))
    for ad in by_name.values():
        ad.link_local_only = bool(ad.ipv4) and all(ip.startswith("169.254.") for ip in ad.ipv4)
    res = list(by_name.values())
    _ADAPTER_CACHE = (now, res)
    return res


def _fallback_adapters() -> list[Adapter]:
    ips: set[str] = set()
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ips.add(info[4][0])
    except OSError:
        pass
    return [Adapter(name=f"ip-{ip}", ipv4=[ip], prefix=[24], status="Up",
                    link_local_only=ip.startswith("169.254.")) for ip in sorted(ips)]


def candidate_cable_adapters(adapters: list[Adapter] | None = None) -> list[Adapter]:
    """Physical, wired, link-up adapters - the likely direct-cable port."""
    adapters = adapters if adapters is not None else list_adapters()
    return [a for a in adapters if not a.virtual and a.kind != "wifi" and a.status.lower() == "up"]


def same_subnet(ip_a: str, ip_b: str, prefix: int) -> bool:
    net = ipaddress.ip_network(f"{ip_a}/{prefix}", strict=False)
    return ipaddress.ip_address(ip_b) in net


def valid_ipv4(value: str) -> bool:
    try:
        return isinstance(ipaddress.ip_address(value), ipaddress.IPv4Address)
    except ValueError:
        return False


def primary_lan_ip(prefer_cable: bool = True) -> str:
    """Best IPv4 to advertise: wired physical first, then physical Wi-Fi (never virtual adapters)."""
    adapters = list_adapters()
    if prefer_cable:
        for a in candidate_cable_adapters(adapters):
            for ip in a.ipv4:
                if not ip.startswith("127."):
                    return ip
    for a in adapters:
        if not a.virtual and a.status.lower() == "up":
            for ip in a.ipv4:
                if not ip.startswith("127."):
                    return ip
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("192.0.2.1", 9))  # TEST-NET-1, nothing is actually sent
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return "127.0.0.1"


def active_link_summary() -> dict[str, str]:
    """Return {'mode': 'ethernet'|'wifi'|'local', 'ip': ..., 'adapter': ...}."""
    for a in candidate_cable_adapters():
        for ip in a.ipv4:
            if not ip.startswith("127."):
                return {"mode": "ethernet", "ip": ip, "adapter": a.name}
    for a in list_adapters():
        if not a.virtual and a.kind == "wifi" and a.status.lower() == "up":
            for ip in a.ipv4:
                if not ip.startswith("127."):
                    return {"mode": "wifi", "ip": ip, "adapter": a.name}
    return {"mode": "local", "ip": primary_lan_ip(prefer_cable=False), "adapter": "loopback"}


def ip_for_peer(peer_ip: str) -> str:
    """Return the local IPv4 sharing a subnet with peer_ip (cable preferred)."""
    adapters = list_adapters()
    # Prefer wired physical adapter on the same subnet first
    for a in candidate_cable_adapters(adapters):
        for ip, pfx in zip(a.ipv4, a.prefix):
            if valid_ipv4(peer_ip) and same_subnet(ip, peer_ip, pfx):
                return ip
    # Otherwise any physical adapter (e.g., Wi-Fi) on the same subnet
    for a in adapters:
        if a.virtual or a.status.lower() != "up":
            continue
        for ip, pfx in zip(a.ipv4, a.prefix):
            if valid_ipv4(peer_ip) and same_subnet(ip, peer_ip, pfx):
                return ip
    return primary_lan_ip(prefer_cable=True)


def broadcast_addresses() -> list[str]:
    """Directed broadcast per physical adapter, plus the limited broadcast."""
    out = {"255.255.255.255"}
    for a in list_adapters():
        if a.virtual or a.status.lower() != "up":
            continue
        for ip, pfx in zip(a.ipv4, a.prefix):
            if ip.startswith("127."):
                continue
            try:
                out.add(str(ipaddress.ip_network(f"{ip}/{pfx}", strict=False).broadcast_address))
            except ValueError:
                pass
    return sorted(out)
