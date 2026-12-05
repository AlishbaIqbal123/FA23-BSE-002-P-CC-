"""Constants for standalone LANShare (ports, direct-cable defaults, virtual adapter hints)."""

from __future__ import annotations

APP_NAME = "LANShare"

# Network ports (one TCP streaming port + one UDP peer discovery port).
LANSHARE_TCP_PORT = 9443
LANSHARE_UDP_PORT = 37021

# Default direct-cable subnet used by tools/netsetup.py.
CABLE_SUBNET = "192.168.50.0/24"
CABLE_SERVER_IP = "192.168.50.1"
CABLE_CLIENT_IP = "192.168.50.2"
CABLE_PREFIX = 24

# Adapter name fragments treated as virtual (never used for the cable link).
VIRTUAL_ADAPTER_HINTS = (
    "vmware", "vmnet", "virtualbox", "vbox", "hyper-v", "vethernet", "wsl",
    "loopback", "tap-", "tun", "tailscale", "zerotier", "docker", "bluetooth",
    "wi-fi direct", "hosted network", "local area connection*", "wan miniport",
    "teredo", "isatap", "6to4", "npcap", "pcap", "wireguard", "nordlynx",
    "wintun", "openvpn", "vpn", "hamachi", "radmin",
)
