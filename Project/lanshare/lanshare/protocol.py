"""Binary TCP framing and UDP peer discovery for LANShare."""

from __future__ import annotations

import concurrent.futures
import hashlib
import ipaddress
import json
import os
import socket
import struct
import subprocess
import threading
import time
from pathlib import Path
from typing import Any

LANSHARE_TCP_PORT = 9443
LANSHARE_UDP_PORT = 37021
LANSHARE_DISCOVER_MAGIC = b"LANSHARE_DISCOVER_V1"
LANSHARE_REPLY_PREFIX = b"LANSHARE_PEER_V1:"

CHUNK_SIZE = 256 * 1024  # 256 KiB streaming chunks for smooth synced progress
MAX_FRAME_LEN = 16 * 1024 * 1024


def send_frame(sock: socket.socket, msg_type: int, payload: bytes) -> None:
    header = struct.pack(">BI", msg_type, len(payload))
    sock.sendall(header)
    if payload:
        sock.sendall(payload)


def recv_exact(sock: socket.socket, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise ConnectionError("Socket closed prematurely")
        buf.extend(chunk)
    return bytes(buf)


def recv_frame(sock: socket.socket) -> tuple[int, bytes]:
    header = recv_exact(sock, 5)
    msg_type, length = struct.unpack(">BI", header)
    payload = recv_exact(sock, length) if length > 0 else b""
    return msg_type, payload


# Frame types
FT_META = 1       # JSON metadata for transfer session
FT_FILE_HDR = 2   # JSON {rel_path, size, sha256}
FT_FILE_DATA = 3  # raw file chunk
FT_FILE_END = 4   # end of current file
FT_BATCH_END = 5  # end of transfer session
FT_ACK = 6        # JSON {ok, error, saved_count, total_bytes}
FT_PROGRESS = 7   # JSON live receiver->sender progress sync
FT_PING = 8       # Lightweight reachability / peer-info probe
FT_CHAT = 9       # Peer-to-peer chat / broadcast message JSON

VALID_FRAME_TYPES = {
    FT_META, FT_FILE_HDR, FT_FILE_DATA, FT_FILE_END, FT_BATCH_END, FT_ACK, FT_PROGRESS, FT_PING, FT_CHAT,
}


def recv_initial_frame(sock: socket.socket) -> tuple[int, bytes] | None:
    """Read initial frame gracefully; return None on 0-byte probes or HTTP browser hits."""
    first = sock.recv(1)
    if not first:
        return None
    header = first + recv_exact(sock, 4)
    if header[:4] in (b"GET ", b"POST", b"HEAD", b"PUT ", b"OPTI", b"PRI "):
        try:
            sock.sendall(
                b"HTTP/1.1 200 OK\r\n"
                b"Content-Type: text/plain\r\n"
                b"Content-Length: 65\r\n"
                b"Connection: close\r\n\r\n"
                b"LANShare TCP Receiver Port (:9443) is active and ready for files."
            )
        except OSError:
            pass
        return None
    msg_type, length = struct.unpack(">BI", header)
    if msg_type not in VALID_FRAME_TYPES or length > MAX_FRAME_LEN:
        raise ValueError(f"Invalid LANShare frame header: type={msg_type}, len={length}")
    payload = recv_exact(sock, length) if length > 0 else b""
    return msg_type, payload


def safe_rel_path(rel: str) -> Path:
    parts = [p for p in rel.replace("\\", "/").split("/") if p and p not in (".", "..") and ":" not in p]
    if not parts:
        raise ValueError(f"Unsafe relative path: {rel!r}")
    return Path(*parts)


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while buf := f.read(CHUNK_SIZE):
            h.update(buf)
    return h.hexdigest()


class PeerDiscoveryResponder:
    """Answers LANShare UDP discovery probes when Receiver mode is active."""

    def __init__(self, info_fn, port: int = LANSHARE_UDP_PORT) -> None:
        self._info_fn = info_fn
        self._port = port
        self._sock: socket.socket | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def start(self) -> None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("0.0.0.0", self._port))
        sock.settimeout(0.5)
        self._sock = sock
        self._thread = threading.Thread(target=self._loop, daemon=True)
        self._thread.start()

    def _loop(self) -> None:
        assert self._sock is not None
        while not self._stop.is_set():
            try:
                data, addr = self._sock.recvfrom(1024)
            except socket.timeout:
                continue
            except OSError:
                break
            if data.strip() == LANSHARE_DISCOVER_MAGIC:
                try:
                    info = self._info_fn(addr[0])
                    self._sock.sendto(LANSHARE_REPLY_PREFIX + json.dumps(info).encode(), addr)
                except OSError:
                    break

    def stop(self) -> None:
        self._stop.set()
        if self._sock:
            try:
                self._sock.close()
            except OSError:
                pass
        if self._thread:
            self._thread.join(timeout=2)


def _arp_neighbors() -> list[str]:
    """Return IPv4 neighbor addresses from the OS ARP cache."""
    if os.name != "nt":
        return []
    try:
        out = subprocess.run(
            ["arp", "-a"],
            capture_output=True,
            text=True,
            timeout=1.5,
            creationflags=0x08000000,
        ).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    seen: list[str] = []
    for line in out.splitlines():
        parts = line.split()
        if not parts:
            continue
        cand = parts[0]
        try:
            addr = ipaddress.ip_address(cand)
        except ValueError:
            continue
        if (
            isinstance(addr, ipaddress.IPv4Address)
            and not addr.is_multicast
            and not addr.is_loopback
            and not addr.is_link_local
            and not cand.endswith(".255")
            and cand not in seen
        ):
            seen.append(cand)
    return seen


def _tcp_ping_peer(ip: str, tcp_port: int = LANSHARE_TCP_PORT, timeout: float = 0.35) -> dict[str, Any] | None:
    """Fallback TCP FT_PING probe when UDP broadcast/unicast is blocked."""
    try:
        with socket.create_connection((ip, tcp_port), timeout=timeout) as s:
            s.settimeout(timeout)
            send_frame(s, FT_PING, b"")
            ft, payload = recv_frame(s)
            if ft == FT_ACK:
                info = json.loads(payload.decode("utf-8"))
                if info.get("pong"):
                    info.setdefault("ip", ip)
                    info["_src_ip"] = ip
                    info.setdefault("port", tcp_port)
                    info.setdefault("hostname", ip)
                    return info
    except (OSError, ValueError, json.JSONDecodeError):
        return None
    return None


def discover_peers(timeout: float = 2.0, port: int = LANSHARE_UDP_PORT,
                   targets: list[str] | None = None, mode: str = "all") -> list[dict[str, Any]]:
    from shared.netinfo import (
        list_adapters, mode_broadcast_addresses, same_subnet, valid_ipv4,
    )
    explicit_targets = targets is not None
    ads = list_adapters()
    wired = [a for a in ads if not a.virtual and a.kind == "ethernet" and a.status.lower() == "up"]
    wifis = [a for a in ads if not a.virtual and a.kind == "wifi" and a.status.lower() == "up"]
    local_ips = {"127.0.0.1"} | {ip for a in ads for ip in a.ipv4 if ip}

    found: dict[str, dict[str, Any]] = {}
    if explicit_targets:
        scan_targets = list(targets or [])
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
        sock.settimeout(0.25)
        sockets: list[tuple[socket.socket, list[str], list[str]]] = [(sock, scan_targets, [])]
    else:
        scan_ads = wired if mode == "lan" else (wifis if mode == "wifi" else (wired + wifis))
        sockets = []
        bound_ips: set[str] = set()
        for a in scan_ads:
            for a_ip, pfx in zip(a.ipv4, a.prefix):
                if not valid_ipv4(a_ip) or a_ip.startswith("127.") or a_ip.startswith("169.254.") or a_ip in bound_ips:
                    continue
                bcast_list = ["255.255.255.255"]
                unicast_list: list[str] = []
                try:
                    net = ipaddress.ip_network(f"{a_ip}/{pfx}", strict=False)
                    bcast_list.insert(0, str(net.broadcast_address))
                    if 22 <= pfx <= 30:
                        unicast_list = [str(h) for h in net.hosts() if str(h) != a_ip]
                except ValueError:
                    pass
                try:
                    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                    s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                    s.bind((a_ip, 0))
                    s.settimeout(0.05)
                    sockets.append((s, bcast_list, unicast_list))
                    bound_ips.add(a_ip)
                except OSError:
                    pass
        if not sockets:
            s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
            s.settimeout(0.15)
            sockets.append((s, mode_broadcast_addresses(mode, ads), []))

    deadline = time.monotonic() + timeout
    last_bcast = 0.0
    unicast_sent = False
    try:
        while time.monotonic() < deadline:
            if time.monotonic() - last_bcast > 0.7:
                for s, b_targets, _ in sockets:
                    for t in b_targets:
                        try:
                            s.sendto(LANSHARE_DISCOVER_MAGIC, (t, port))
                        except OSError:
                            pass
                last_bcast = time.monotonic()
            if not unicast_sent:
                unicast_sent = True
                for s, _, u_targets in sockets:
                    for t in u_targets:
                        try:
                            s.sendto(LANSHARE_DISCOVER_MAGIC, (t, port))
                        except OSError:
                            pass
            got_any = False
            for s, _, _ in sockets:
                while True:
                    try:
                        data, addr = s.recvfrom(4096)
                    except (socket.timeout, BlockingIOError, OSError):
                        break
                    got_any = True
                    if data.startswith(LANSHARE_REPLY_PREFIX):
                        try:
                            info = json.loads(data[len(LANSHARE_REPLY_PREFIX):])
                            info.setdefault("ip", addr[0])
                            info["_src_ip"] = addr[0]
                            key = f"{info.get('hostname', addr[0])}:{info.get('port', LANSHARE_TCP_PORT)}:{addr[0]}"
                            found[key] = info
                        except Exception:  # noqa: BLE001
                            pass
            if not got_any:
                time.sleep(0.05)
    finally:
        for s, _, _ in sockets:
            try:
                s.close()
            except OSError:
                pass

    def _on_adapters(ip: str, group) -> bool:
        if not valid_ipv4(ip) or ip.startswith("127."):
            return False
        return any(same_subnet(a_ip, ip, pfx) for a in group for a_ip, pfx in zip(a.ipv4, a.prefix))

    if not explicit_targets:
        scan_ads = wired if mode == "lan" else (wifis if mode == "wifi" else (wired + wifis))
        already = {
            ip for p in found.values()
            for ip in (p.get("_src_ip", ""), p.get("ip", ""), p.get("lan_ip", ""), p.get("wifi_ip", ""))
            if ip
        }
        arp_cands = [
            ip for ip in _arp_neighbors()
            if ip not in local_ips and ip not in already and _on_adapters(ip, scan_ads)
        ][:12]
        if arp_cands:
            with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
                for res in pool.map(_tcp_ping_peer, arp_cands):
                    if res:
                        k = f"{res.get('hostname', res['ip'])}:{res.get('port', LANSHARE_TCP_PORT)}:{res['ip']}"
                        found[k] = res

    out: list[dict[str, Any]] = []
    seen_peers: set[tuple[str, int]] = set()
    for p in found.values():
        src_ip = p.pop("_src_ip", p.get("ip", ""))
        lan_ip = p.get("lan_ip") or (p.get("ip") if _on_adapters(p.get("ip", ""), wired) else "")
        wifi_ip = p.get("wifi_ip") or (p.get("ip") if _on_adapters(p.get("ip", ""), wifis) else "")
        supports_lan = bool(lan_ip and _on_adapters(lan_ip, wired)) or _on_adapters(src_ip, wired)
        supports_wifi = bool(wifi_ip and _on_adapters(wifi_ip, wifis)) or _on_adapters(src_ip, wifis)

        if mode == "lan" and supports_lan:
            chosen_ip = lan_ip if (lan_ip and _on_adapters(lan_ip, wired)) else src_ip
            transport = "lan"
        elif mode == "wifi" and supports_wifi:
            chosen_ip = wifi_ip if (wifi_ip and _on_adapters(wifi_ip, wifis)) else src_ip
            transport = "wifi"
        elif supports_lan:
            chosen_ip = lan_ip or p.get("ip") or src_ip
            transport = "lan"
        elif supports_wifi:
            chosen_ip = wifi_ip or p.get("ip") or src_ip
            transport = "wifi"
        else:
            chosen_ip = p.get("ip") or src_ip
            transport = "loopback" if chosen_ip.startswith("127.") else "other"

        if not explicit_targets:
            if chosen_ip in local_ips:
                continue
            if mode == "lan" and not supports_lan:
                continue
            if mode == "wifi" and not supports_wifi:
                continue

        peer_key = (chosen_ip, int(p.get("port", LANSHARE_TCP_PORT)))
        if peer_key in seen_peers:
            continue
        seen_peers.add(peer_key)

        p["ip"] = chosen_ip
        p["transport"] = transport
        p["supports_lan"] = supports_lan
        p["supports_wifi"] = supports_wifi
        out.append(p)

    return sorted(out, key=lambda p: (p.get("transport") != "lan", p.get("ip", "")))
