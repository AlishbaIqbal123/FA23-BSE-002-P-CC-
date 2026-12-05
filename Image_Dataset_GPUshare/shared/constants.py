"""Constants both sides must agree on (single source of truth)."""

from __future__ import annotations

PROTOCOL_VERSION = "1.0"
APP_NAME = "GPUshare"

# Network ports (one HTTPS/WSS port + one UDP discovery port).
API_PORT = 7575
DISCOVERY_PORT = 37020

# Default direct-cable subnet used by tools/netsetup.py.
CABLE_SUBNET = "192.168.50.0/24"
CABLE_SERVER_IP = "192.168.50.1"
CABLE_CLIENT_IP = "192.168.50.2"
CABLE_PREFIX = 24

# Discovery wire format.
DISCOVERY_MAGIC = b"GPUSHARE_DISCOVER_V1"
DISCOVERY_REPLY_PREFIX = b"GPUSHARE_ANNOUNCE_V1:"

# Transfer.
CHUNK_BYTES = 4 * 1024 * 1024
PARALLEL_STREAMS = 4

# Private ranges the server will accept connections from.
ALLOWED_SUBNETS = (
    "127.0.0.0/8",
    "10.0.0.0/8",
    "172.16.0.0/12",
    "192.168.0.0/16",
    "169.254.0.0/16",
)

# Adapter name fragments treated as virtual (never used for the cable link).
VIRTUAL_ADAPTER_HINTS = (
    "vmware", "virtualbox", "vbox", "hyper-v", "vethernet", "wsl",
    "loopback", "tap-", "tailscale", "zerotier", "docker", "bluetooth",
)
