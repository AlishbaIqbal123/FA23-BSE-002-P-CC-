"""Binary TCP framing and UDP peer discovery for LANShare."""

from __future__ import annotations

import hashlib
import json
import socket
import struct
import threading
import time
from pathlib import Path
from typing import Any

LANSHARE_TCP_PORT = 9443
LANSHARE_UDP_PORT = 37021
LANSHARE_DISCOVER_MAGIC = b"LANSHARE_DISCOVER_V1"
LANSHARE_REPLY_PREFIX = b"LANSHARE_PEER_V1:"

CHUNK_SIZE = 256 * 1024  # 256 KiB streaming chunks for smooth synced progress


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


def discover_peers(timeout: float = 2.0, port: int = LANSHARE_UDP_PORT,
                   targets: list[str] | None = None, mode: str = "all") -> list[dict[str, Any]]:
    from shared.netinfo import (
        list_adapters, mode_broadcast_addresses, same_subnet, valid_ipv4,
    )
    explicit_targets = targets is not None
    targets = targets or mode_broadcast_addresses(mode)
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    sock.settimeout(0.25)
    found: dict[str, dict[str, Any]] = {}
    deadline = time.monotonic() + timeout
    last_send = 0.0
    try:
        while time.monotonic() < deadline:
            if time.monotonic() - last_send > 0.7:
                for t in targets:
                    try:
                        sock.sendto(LANSHARE_DISCOVER_MAGIC, (t, port))
                    except OSError:
                        pass
                last_send = time.monotonic()
            try:
                data, addr = sock.recvfrom(4096)
            except socket.timeout:
                continue
            except OSError:
                break
            if data.startswith(LANSHARE_REPLY_PREFIX):
                try:
                    info = json.loads(data[len(LANSHARE_REPLY_PREFIX):])
                    info.setdefault("ip", addr[0])
                    info["_src_ip"] = addr[0]
                    key = f"{info.get('hostname', addr[0])}:{info.get('port', LANSHARE_TCP_PORT)}:{addr[0]}"
                    found[key] = info
                except Exception:  # noqa: BLE001
                    pass
    finally:
        sock.close()

    ads = list_adapters()
    wired = [a for a in ads if not a.virtual and a.kind != "wifi" and a.status.lower() == "up"]
    wifis = [a for a in ads if not a.virtual and a.kind == "wifi" and a.status.lower() == "up"]

    def _on_adapters(ip: str, group) -> bool:
        if not valid_ipv4(ip) or ip.startswith("127."):
            return False
        return any(same_subnet(a_ip, ip, pfx) for a in group for a_ip, pfx in zip(a.ipv4, a.prefix))

    out: list[dict[str, Any]] = []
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

        if not explicit_targets and mode in ("lan", "wifi"):
            if mode == "lan" and not supports_lan:
                continue
            if mode == "wifi" and not supports_wifi:
                continue

        p["ip"] = chosen_ip
        p["transport"] = transport
        p["supports_lan"] = supports_lan
        p["supports_wifi"] = supports_wifi
        out.append(p)

    return sorted(out, key=lambda p: (p.get("transport") != "lan", p.get("ip", "")))
