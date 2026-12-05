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


def _ps_json_raw(script: str, timeout: float = 4.0):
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
        return json.loads(out)
    except json.JSONDecodeError:
        return None


def _ps_json(script: str, timeout: float = 3.0):
    data = _ps_json_raw(script, timeout=timeout)
    if data is None:
        return None
    return data if isinstance(data, list) else [data]


def _as_list(val) -> list:
    if val is None:
        return []
    return val if isinstance(val, list) else [val]


def _is_virtual(name: str, desc: str) -> bool:
    if "*" in name:
        return True
    text = f"{name} {desc}".lower()
    return any(h in text for h in VIRTUAL_ADAPTER_HINTS)


def _kind(name: str, desc: str) -> str:
    text = f"{name} {desc}".lower()
    if any(k in text for k in ("wi-fi", "wifi", "wireless", "wlan", "802.11")):
        return "wifi"
    if any(k in text for k in (
        "ethernet", "eth", "en0", "enp", "eno", "ens", "gbe", "gigabit",
        "realtek", "intel(r) ethernet", "usb 10/100", "rj45", "local area connection", "lan",
    )):
        return "ethernet"
    return "other"


def _netmask_to_prefix(mask: str | None) -> int:
    if not mask:
        return 24
    try:
        return ipaddress.IPv4Network(f"0.0.0.0/{mask}").prefixlen
    except ValueError:
        return 24


def _psutil_adapters() -> list[Adapter] | None:
    try:
        import psutil
        stats = psutil.net_if_stats()
        addrs = psutil.net_if_addrs()
    except Exception:  # noqa: BLE001
        return None

    out: list[Adapter] = []
    af_link = getattr(psutil, "AF_LINK", None)
    for name in sorted(set(stats) | set(addrs)):
        st = stats.get(name)
        al = addrs.get(name, [])
        is_up = bool(st and st.isup)
        raw_spd = int(getattr(st, "speed", 0) or 0) if st else 0
        if raw_spd >= 1000 and raw_spd % 1000 == 0:
            speed = f"{raw_spd // 1000} Gbps"
        elif raw_spd > 0:
            speed = f"{raw_spd} Mbps"
        else:
            speed = ""
        mac = ""
        ipv4: list[str] = []
        prefix: list[int] = []
        for a in al:
            if af_link is not None and a.family == af_link and a.address:
                mac = a.address
            elif a.family == socket.AF_INET and a.address:
                ipv4.append(a.address)
                prefix.append(_netmask_to_prefix(a.netmask))
        out.append(Adapter(
            name=name,
            description=name,
            status="Up" if is_up else "Disconnected",
            mac=mac,
            speed=speed,
            ipv4=ipv4,
            prefix=prefix,
            dhcp=None,
            virtual=_is_virtual(name, ""),
            link_local_only=bool(ipv4) and all(ip.startswith("169.254.") for ip in ipv4),
            kind=_kind(name, ""),
        ))
    return out


def list_adapters(use_cache: bool = True) -> list[Adapter]:
    """Enumerate adapters with IPv4, link status and a virtual/physical verdict."""
    global _ADAPTER_CACHE
    now = _time.monotonic()
    if use_cache and _ADAPTER_CACHE and (now - _ADAPTER_CACHE[0]) < 5.0:
        return _ADAPTER_CACHE[1]

    res = _psutil_adapters()
    if res is None:
        if os.name == "nt":
            raw = _ps_json_raw(
                "$a = Get-NetAdapter | Select-Object Name,InterfaceDescription,Status,MacAddress,LinkSpeed; "
                "$b = Get-NetIPAddress -AddressFamily IPv4 | Select-Object InterfaceAlias,IPAddress,PrefixLength; "
                "$c = Get-NetIPInterface -AddressFamily IPv4 | Select-Object InterfaceAlias,Dhcp; "
                "@{adapters=@($a); addrs=@($b); ifaces=@($c)} | ConvertTo-Json -Depth 4 -Compress",
                timeout=4.0,
            )
            if isinstance(raw, dict) and raw.get("adapters") is not None:
                adapters = _as_list(raw.get("adapters"))
                addrs = _as_list(raw.get("addrs"))
                ifaces = _as_list(raw.get("ifaces"))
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
                for row in addrs:
                    ad = by_name.get(row.get("InterfaceAlias", ""))
                    if ad:
                        ad.ipv4.append(row.get("IPAddress", ""))
                        ad.prefix.append(int(row.get("PrefixLength", 0) or 0))
                for row in ifaces:
                    ad = by_name.get(row.get("InterfaceAlias", ""))
                    if ad:
                        dhcp = row.get("Dhcp")
                        ad.dhcp = (str(dhcp).lower() in ("enabled", "1", "true"))
                for ad in by_name.values():
                    ad.link_local_only = bool(ad.ipv4) and all(ip.startswith("169.254.") for ip in ad.ipv4)
                res = list(by_name.values())
        if res is None:
            res = _fallback_adapters()

    _ADAPTER_CACHE = (_time.monotonic(), res)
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
    return [a for a in adapters if not a.virtual and a.kind == "ethernet" and a.status.lower() == "up"]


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


def _summarize_mode(mode: str, candidates: list[Adapter]) -> dict:
    label = "Direct LAN (Ethernet)" if mode == "lan" else "Same Wi-Fi"
    up_ads = [a for a in candidates if a.status.lower() == "up"]
    if mode == "lan":
        up_ads.sort(key=lambda a: (a.kind != "ethernet", a.link_local_only or not a.ipv4))

    for a in up_ads:
        for ip, pfx in zip(a.ipv4, a.prefix):
            if valid_ipv4(ip) and not ip.startswith("127.") and not ip.startswith("169.254."):
                bcast = ""
                try:
                    bcast = str(ipaddress.ip_network(f"{ip}/{pfx}", strict=False).broadcast_address)
                except ValueError:
                    pass
                return {
                    "mode": mode, "available": True, "link_up": True, "link_local": False,
                    "ip": ip, "prefix": pfx, "adapter": a.name, "speed": a.speed,
                    "broadcast": bcast, "issue": "",
                }

    for a in up_ads:
        for ip, pfx in zip(a.ipv4, a.prefix):
            if valid_ipv4(ip) and ip.startswith("169.254."):
                hint = (
                    f"Ethernet '{a.name}' has link-local IP {ip} (no static IP / DHCP). "
                    "Assign matching static IPs (e.g. 192.168.50.1 / 192.168.50.2) or switch to Same Wi-Fi."
                    if mode == "lan"
                    else f"Wi-Fi '{a.name}' has link-local IP {ip} (no router IP). Reconnect to Wi-Fi."
                )
                return {
                    "mode": mode, "available": False, "link_up": True, "link_local": True,
                    "ip": ip, "prefix": pfx, "adapter": a.name, "speed": a.speed,
                    "broadcast": "169.254.255.255", "issue": hint,
                }

    if up_ads:
        a = up_ads[0]
        return {
            "mode": mode, "available": False, "link_up": True, "link_local": False,
            "ip": "", "prefix": 24, "adapter": a.name, "speed": a.speed,
            "broadcast": "", "issue": f"{label} adapter '{a.name}' is up but has no IPv4 address.",
        }

    if candidates:
        a = candidates[0]
        issue = (
            f"LAN cable is not connected ('{a.name}' is {a.status}). Plug in the Ethernet cable or switch to Same Wi-Fi."
            if mode == "lan"
            else f"Wi-Fi is disconnected ('{a.name}' is {a.status}). Connect both PCs to the same Wi-Fi or use Direct LAN."
        )
        return {
            "mode": mode, "available": False, "link_up": False, "link_local": False,
            "ip": "", "prefix": 24, "adapter": a.name, "speed": a.speed,
            "broadcast": "", "issue": issue,
        }

    return {
        "mode": mode, "available": False, "link_up": False, "link_local": False,
        "ip": "", "prefix": 24, "adapter": "", "speed": "",
        "broadcast": "",
        "issue": f"No physical {label} adapter detected on this PC.",
    }


def network_modes_status(adapters: list[Adapter] | None = None) -> dict:
    """Return connection readiness and IPs for both 'lan' (Ethernet) and 'wifi' modes."""
    ads = adapters if adapters is not None else list_adapters()
    lan_cands = [a for a in ads if not a.virtual and a.kind == "ethernet"]
    wifi_cands = [a for a in ads if not a.virtual and a.kind == "wifi"]
    lan = _summarize_mode("lan", lan_cands)
    wifi = _summarize_mode("wifi", wifi_cands)
    rec = "lan" if lan["available"] else ("wifi" if wifi["available"] else "none")
    return {
        "lan": lan,
        "wifi": wifi,
        "recommended_mode": rec,
        "any_connected": bool(lan["available"] or wifi["available"]),
        "adapters": [a.to_dict() for a in ads],
    }


def mode_broadcast_addresses(mode: str = "all", adapters: list[Adapter] | None = None) -> list[str]:
    """Broadcast addresses scoped to 'lan', 'wifi', or 'all' physical adapters."""
    ads = adapters if adapters is not None else list_adapters()
    if mode not in ("lan", "wifi"):
        out = {"255.255.255.255"}
        for a in ads:
            if a.virtual or a.status.lower() != "up":
                continue
            for ip, pfx in zip(a.ipv4, a.prefix):
                if not ip.startswith("127."):
                    try:
                        out.add(str(ipaddress.ip_network(f"{ip}/{pfx}", strict=False).broadcast_address))
                    except ValueError:
                        pass
        return sorted(out)

    out = {"255.255.255.255"}
    for a in ads:
        if a.virtual or a.status.lower() != "up":
            continue
        if mode == "lan" and a.kind != "ethernet":
            continue
        if mode == "wifi" and a.kind != "wifi":
            continue
        for ip, pfx in zip(a.ipv4, a.prefix):
            if ip.startswith("127."):
                continue
            try:
                out.add(str(ipaddress.ip_network(f"{ip}/{pfx}", strict=False).broadcast_address))
            except ValueError:
                pass
    return sorted(out)
