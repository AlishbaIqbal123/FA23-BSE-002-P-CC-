import argparse

from shared import netinfo
from shared.netinfo import Adapter
from tools import netsetup


def _fake_adapters():
    return [
        Adapter(name="Ethernet", description="Realtek PCIe GbE", status="Up", kind="ethernet",
                ipv4=["169.254.10.20"], prefix=[16], dhcp=True, link_local_only=True),
        Adapter(name="Wi-Fi", description="Intel Wi-Fi 6", status="Up", kind="wifi",
                ipv4=["192.168.100.3"], prefix=[24], dhcp=True),
    ]


def _wifi_only_adapters():
    return [
        Adapter(name="Wi-Fi", description="Intel Wi-Fi 6", status="Up", kind="wifi",
                ipv4=["192.168.100.3"], prefix=[24], dhcp=True),
    ]


def test_netsetup_set_and_firewall_dry_run(monkeypatch, capsys):
    monkeypatch.setattr(netsetup, "list_adapters", _fake_adapters)
    rc_srv = netsetup.main(["set", "--role", "server", "--dry-run"])
    rc_cli = netsetup.main(["set", "--role", "client", "--dry-run"])
    rc_fw_s = netsetup.main(["firewall", "--role", "server", "--dry-run"])
    rc_fw_c = netsetup.main(["firewall", "--role", "client", "--dry-run"])
    rc_rev = netsetup.main(["revert", "--dry-run"])
    assert rc_srv == 0 and rc_cli == 0 and rc_fw_s == 0 and rc_fw_c == 0 and rc_rev == 0

    out = capsys.readouterr().out
    assert "address=192.168.50.1" in out
    assert "address=192.168.50.2" in out
    assert "localport=7575" in out
    assert "localport=37020" in out
    assert "localport=9443" in out
    assert "localport=37021" in out
    assert "protocol=icmpv4:8,any" in out
    assert "remoteip=192.168.50.0/24,LocalSubnet" in out


def test_ethernet_first_and_wifi_fallback(monkeypatch, capsys):
    dual = [
        Adapter(name="Ethernet", description="Realtek GbE", status="Up", kind="ethernet",
                ipv4=["192.168.50.1"], prefix=[24], dhcp=False),
        Adapter(name="Wi-Fi", description="Intel Wi-Fi 6", status="Up", kind="wifi",
                ipv4=["192.168.100.3"], prefix=[24], dhcp=True),
    ]
    monkeypatch.setattr(netinfo, "list_adapters", lambda: dual)
    assert netinfo.active_link_summary()["mode"] == "ethernet"
    assert netinfo.ip_for_peer("192.168.50.2") == "192.168.50.1"
    assert netinfo.ip_for_peer("192.168.100.27") == "192.168.100.3"

    # Without Ethernet cable, falls back to Wi-Fi and wizard skips IP overwrite
    monkeypatch.setattr(netinfo, "list_adapters", _wifi_only_adapters)
    monkeypatch.setattr(netsetup, "list_adapters", _wifi_only_adapters)
    monkeypatch.setattr(netsetup, "candidate_cable_adapters", lambda adapters=None: [])
    assert netinfo.active_link_summary() == {"mode": "wifi", "ip": "192.168.100.3", "adapter": "Wi-Fi"}
    rc = netsetup.main(["wizard", "--role", "client", "--dry-run"])
    assert rc == 0
    assert "WIFI fallback (192.168.100.3)" in capsys.readouterr().out
