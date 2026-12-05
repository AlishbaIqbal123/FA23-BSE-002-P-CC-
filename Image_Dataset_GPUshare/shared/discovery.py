"""UDP LAN discovery: server announces itself, client finds it."""

from __future__ import annotations

import json
import logging
import socket
import threading
import time

from .constants import DISCOVERY_MAGIC, DISCOVERY_PORT, DISCOVERY_REPLY_PREFIX
from .netinfo import broadcast_addresses
from .schemas import ServerAnnouncement

LOG = logging.getLogger("gpushare.discovery")


class DiscoveryResponder:
    """Server side: answers DISCOVER probes with a ServerAnnouncement."""

    def __init__(self, announcement_factory, port: int = DISCOVERY_PORT, bind: str = "0.0.0.0"):
        self._factory = announcement_factory
        self._port = port
        self._bind = bind
        self._sock: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()

    def start(self) -> None:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((self._bind, self._port))
        sock.settimeout(0.5)
        self._sock = sock
        self._thread = threading.Thread(target=self._loop, name="discovery-responder", daemon=True)
        self._thread.start()
        LOG.info("discovery responder listening on udp/%d", self._port)

    def _loop(self) -> None:
        assert self._sock is not None
        while not self._stop.is_set():
            try:
                data, addr = self._sock.recvfrom(1024)
            except socket.timeout:
                continue
            except OSError:
                break
            if data.strip() != DISCOVERY_MAGIC:
                continue
            try:
                ann: ServerAnnouncement = self._factory(addr[0])
                self._sock.sendto(DISCOVERY_REPLY_PREFIX + ann.model_dump_json().encode(), addr)
            except Exception:  # noqa: BLE001 - never kill the loop
                LOG.exception("failed to answer discovery from %s", addr)

    def stop(self) -> None:
        self._stop.set()
        if self._sock:
            try:
                self._sock.close()
            except OSError:
                pass
        if self._thread:
            self._thread.join(timeout=2)


def discover(timeout: float = 3.0, port: int = DISCOVERY_PORT,
             targets: list[str] | None = None) -> list[ServerAnnouncement]:
    """Client side: broadcast a probe and collect every reply within timeout."""
    targets = targets or broadcast_addresses()
    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
    sock.settimeout(0.3)
    found: dict[str, ServerAnnouncement] = {}
    deadline = time.monotonic() + timeout
    last_send = 0.0
    try:
        while time.monotonic() < deadline:
            if time.monotonic() - last_send > 0.8:
                for t in targets:
                    try:
                        sock.sendto(DISCOVERY_MAGIC, (t, port))
                    except OSError:
                        pass
                last_send = time.monotonic()
            try:
                data, addr = sock.recvfrom(4096)
            except socket.timeout:
                continue
            except OSError:
                break
            if not data.startswith(DISCOVERY_REPLY_PREFIX):
                continue
            try:
                ann = ServerAnnouncement.model_validate(json.loads(data[len(DISCOVERY_REPLY_PREFIX):]))
            except Exception:  # noqa: BLE001
                continue
            if not ann.ip:
                ann.ip = addr[0]
            found[ann.server_id] = ann
    finally:
        sock.close()
    # Prefer wired cable subnet (e.g. 192.168.50.x) first, then other LAN/Wi-Fi peers
    from .netinfo import candidate_cable_adapters, same_subnet, valid_ipv4
    wired = candidate_cable_adapters()
    def _is_wired(ip: str) -> bool:
        return any(valid_ipv4(ip) and same_subnet(w_ip, ip, pfx) for a in wired for w_ip, pfx in zip(a.ipv4, a.prefix))
    return sorted(found.values(), key=lambda a: (not _is_wired(a.ip), a.ip))
