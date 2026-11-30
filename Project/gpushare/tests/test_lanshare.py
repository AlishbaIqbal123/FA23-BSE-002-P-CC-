import socket
from pathlib import Path
from fastapi.testclient import TestClient

from lanshare.engine import LanShareReceiver, read_history, send_path
from lanshare.protocol import discover_peers, sha256_file
from lanshare.web_app import create_lanshare_ui_app
from shared.netinfo import Adapter, mode_broadcast_addresses, network_modes_status


def _free_port(kind: int) -> int:
    s = socket.socket(socket.AF_INET, kind)
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def test_lanshare_folder_and_compressed_transfer(tmp_path: Path):
    src = tmp_path / "my_folder"
    (src / "sub" / "deep").mkdir(parents=True)
    (src / "a.txt").write_bytes(b"hello lanshare" * 500)
    (src / "sub" / "deep" / "b.bin").write_bytes(bytes(range(256)) * 200)

    save_dir = tmp_path / "recv"
    hist_rx = tmp_path / "rx_hist.json"
    hist_tx = tmp_path / "tx_hist.json"

    tcp_p = _free_port(socket.SOCK_STREAM)
    udp_p = _free_port(socket.SOCK_DGRAM)
    rx = LanShareReceiver(save_dir=save_dir, history_file=hist_rx, tcp_port=tcp_p, udp_port=udp_p)
    rx.start()
    try:
        peers = discover_peers(timeout=1.5, port=udp_p, targets=["127.0.0.1"])
        assert len(peers) == 1 and peers[0]["port"] == tcp_p

        details: list[dict] = []
        # 1. Raw folder transfer preserving nested structure + SHA-256 + progress sync
        res = send_path(
            "127.0.0.1", src, hist_tx, port=tcp_p, compress=False,
            mode="wifi", progress_detail_cb=lambda info: details.append(dict(info)),
        )
        assert res["ok"] and res["files"] == 2
        assert sha256_file(save_dir / "my_folder" / "a.txt") == sha256_file(src / "a.txt")
        assert sha256_file(save_dir / "my_folder" / "sub" / "deep" / "b.bin") == sha256_file(src / "sub" / "deep" / "b.bin")
        assert any(d.get("synced") for d in details)
        assert details[-1]["percent"] == 100.0 and details[-1]["stage"] == "complete"
        assert rx.progress["percent"] == 100.0 and rx.progress["stage"] == "complete"

        # 2. Bulk compressed zip folder transfer
        save_dir2 = tmp_path / "recv2"
        rx.save_dir = save_dir2
        res_zip = send_path("127.0.0.1", src, hist_tx, port=tcp_p, compress=True, mode="lan")
        assert res_zip["ok"] and res_zip["files"] == 2
        assert sha256_file(save_dir2 / "my_folder" / "sub" / "deep" / "b.bin") == sha256_file(src / "sub" / "deep" / "b.bin")

        tx_hist = read_history(hist_tx)
        rx_hist = read_history(hist_rx)
        assert len(tx_hist) == 2 and len(rx_hist) == 2
        assert tx_hist[1]["mode"] == "wifi" and rx_hist[1]["mode"] == "wifi"
    finally:
        rx.stop()


def test_network_modes_lan_and_wifi_status():
    both_up = [
        Adapter(name="Ethernet", status="Up", kind="ethernet", ipv4=["192.168.50.1"], prefix=[24], speed="1 Gbps"),
        Adapter(name="Wi-Fi", status="Up", kind="wifi", ipv4=["192.168.1.42"], prefix=[24], speed="866 Mbps"),
    ]
    st = network_modes_status(both_up)
    assert st["lan"]["available"] is True and st["lan"]["ip"] == "192.168.50.1"
    assert st["wifi"]["available"] is True and st["wifi"]["ip"] == "192.168.1.42"
    assert st["recommended_mode"] == "lan"
    assert "192.168.50.255" in mode_broadcast_addresses("lan", both_up)
    assert "192.168.1.255" not in mode_broadcast_addresses("lan", both_up)
    assert "192.168.1.255" in mode_broadcast_addresses("wifi", both_up)
    assert "192.168.50.255" not in mode_broadcast_addresses("wifi", both_up)

    wifi_only = [
        Adapter(name="Ethernet", status="Disconnected", kind="ethernet"),
        Adapter(name="Wi-Fi", status="Up", kind="wifi", ipv4=["192.168.1.42"], prefix=[24]),
    ]
    st2 = network_modes_status(wifi_only)
    assert st2["lan"]["available"] is False and "not connected" in st2["lan"]["issue"].lower()
    assert st2["wifi"]["available"] is True and st2["recommended_mode"] == "wifi"

    link_local_lan = [
        Adapter(name="Ethernet", status="Up", kind="ethernet", ipv4=["169.254.12.34"], prefix=[16], link_local_only=True),
    ]
    st3 = network_modes_status(link_local_lan)
    assert st3["lan"]["available"] is False and st3["lan"]["link_local"] is True
    assert "169.254.12.34" in st3["lan"]["issue"]
    assert st3["recommended_mode"] == "none" and st3["any_connected"] is False


def test_lanshare_offline_ui_endpoints_and_validation(tmp_path: Path):
    web_dir = Path(__file__).resolve().parent.parent / "web"
    for fname in ("lanshare.html", "lanshare.css"):
        text = (web_dir / fname).read_text(encoding="utf-8")
        assert "http://" not in text and "https://" not in text and "cdn" not in text.lower()
    html = (web_dir / "lanshare.html").read_text(encoding="utf-8")
    assert "applyRole" in html and "Through Same Wi-Fi" in html and "Through Direct LAN" in html

    app = create_lanshare_ui_app(base_dir=tmp_path, auto_start_rx=False)
    c = TestClient(app)
    assert c.get("/").status_code == 200
    assert c.get("/static/lanshare.css").status_code == 200

    st = c.get("/local/lanshare/status")
    assert st.status_code == 200
    sj = st.json()
    assert sj["role"] == "both" and "network" in sj and "network_alert" in sj

    # Mode toggle
    assert c.post("/local/lanshare/mode", json={"mode": "wifi"}).status_code == 200
    assert c.get("/local/lanshare/status").json()["selected_mode"] == "wifi"
    assert c.post("/local/lanshare/mode", json={"mode": "invalid"}).status_code == 400

    # IP and path validation errors return helpful messages
    bad_ip = c.post("/local/lanshare/send", json={"target_ip": "", "port": 9443, "path": str(tmp_path), "mode": "lan"})
    assert bad_ip.status_code == 400 and "missing" in bad_ip.json()["detail"].lower()

    bad_fmt = c.post("/local/lanshare/send", json={"target_ip": "999.999.1.1", "port": 9443, "path": str(tmp_path), "mode": "lan"})
    assert bad_fmt.status_code == 400 and "invalid" in bad_fmt.json()["detail"].lower()

    tp = c.post("/local/lanshare/test-peer", json={"target_ip": "", "port": 9443, "mode": "lan"})
    assert tp.status_code == 200 and tp.json()["ok"] is False

    cli_app = create_lanshare_ui_app(base_dir=tmp_path / "cli", auto_start_rx=None, role="client")
    cs = TestClient(cli_app).get("/local/lanshare/status").json()
    assert cs["role"] == "client" and cs["receiver_running"] is False

    srv_app = create_lanshare_ui_app(base_dir=tmp_path / "srv", auto_start_rx=False, role="server")
    assert TestClient(srv_app).get("/local/lanshare/status").json()["role"] == "server"

    # In-browser role switching
    assert c.post("/local/lanshare/role", json={"role": "server"}).status_code == 200
    assert c.get("/local/lanshare/status").json()["role"] == "server"
    assert c.post("/local/lanshare/role", json={"role": "bad"}).status_code == 400

    # Built-in Network LAN Setup endpoints (dry-run preview + analyze)
    ns_fw = c.post("/local/lanshare/netsetup", json={"action": "firewall", "role": "server", "dry_run": True})
    assert ns_fw.status_code == 200 and ns_fw.json()["ok"] is True
    assert "localport=9443" in ns_fw.json()["log"]

    ns_an = c.post("/local/lanshare/netsetup", json={"action": "analyze", "dry_run": True})
    assert ns_an.status_code == 200 and "Host:" in ns_an.json()["log"]

    assert c.post("/local/lanshare/netsetup", json={"action": "bogus"}).status_code == 400
