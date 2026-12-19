import socket
from pathlib import Path

from lanshare.engine import LanShareReceiver, read_history, send_path, send_path_multi
from lanshare.protocol import discover_peers, sha256_file
import lanshare.web_app as lanshare_web_app
from lanshare.web_app import create_lanshare_ui_app
from shared.netinfo import Adapter, _is_virtual, mode_broadcast_addresses, network_modes_status


class _Resp:
    def __init__(self, r):
        self._r = r
        self.status_code = r.status_code
        self.headers = r.headers
        self.data = r.get_data()

    @property
    def text(self):
        return self.data.decode("utf-8", errors="replace")

    def json(self):
        return self._r.get_json()


class _FlaskTestClient:
    def __init__(self, flask_app):
        self._c = flask_app.test_client()

    def get(self, url, **kw):
        return _Resp(self._c.get(url, **kw))

    def post(self, url, **kw):
        return _Resp(self._c.post(url, **kw))


TestClient = _FlaskTestClient
TestClient.__test__ = False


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
        assert (save_dir2 / "my_folder.zip").exists()
        assert sha256_file(save_dir2 / "my_folder" / "sub" / "deep" / "b.bin") == sha256_file(src / "sub" / "deep" / "b.bin")

        # 2b. Single-file / video compressed .zip transfer
        vid = tmp_path / "demo_clip.mp4"
        vid.write_bytes(b"fake-video-data-" * 1000)
        res_fzip = send_path("127.0.0.1", vid, hist_tx, port=tcp_p, compress=True, mode="wifi")
        assert res_fzip["ok"] and res_fzip["item"] == "demo_clip.zip"
        assert (save_dir2 / "demo_clip.zip").exists()

        tx_hist = read_history(hist_tx)
        rx_hist = read_history(hist_rx)
        assert len(tx_hist) == 3 and len(rx_hist) == 3
        assert tx_hist[2]["mode"] == "wifi" and rx_hist[2]["mode"] == "wifi"

        # 3. 0-byte TCP probes & FT_PING must not trigger false Receive Errors or history entries
        with socket.create_connection(("127.0.0.1", tcp_p), timeout=2.0):
            pass
        ui_app = create_lanshare_ui_app(base_dir=tmp_path / "ui", auto_start_rx=False)
        ui_c = TestClient(ui_app)
        tp = ui_c.post("/local/lanshare/test-peer", json={"target_ip": "127.0.0.1", "port": tcp_p, "mode": "wifi"})
        assert tp.status_code == 200 and tp.json()["ok"] is True
        assert rx.progress["ok"] is True and rx.progress["stage"] != "error"
        assert len(read_history(hist_rx)) == 3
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

    # Virtual / Windows pseudo-adapters & unidentified 'other' adapters never report false Ethernet LAN
    real_like = [
        Adapter(name="Local Area Connection* 1", status="Disconnected", kind="ethernet",
                ipv4=["169.254.229.30"], prefix=[16], virtual=_is_virtual("Local Area Connection* 1", "")),
        Adapter(name="VMware Network Adapter VMnet8", status="Up", kind="other",
                ipv4=["192.168.194.1"], prefix=[24], virtual=_is_virtual("VMware Network Adapter VMnet8", "")),
        Adapter(name="vEthernet (Default Switch)", status="Up", kind="ethernet",
                ipv4=["172.30.208.1"], prefix=[20], virtual=_is_virtual("vEthernet (Default Switch)", "")),
        Adapter(name="Bluetooth Network Connection", status="Disconnected", kind="other",
                ipv4=["169.254.224.43"], prefix=[16], virtual=_is_virtual("Bluetooth Network Connection", "")),
        Adapter(name="ip-192.168.100.3", status="Up", kind="other", ipv4=["192.168.100.3"], prefix=[24], virtual=False),
        Adapter(name="Wi-Fi", status="Up", kind="wifi", ipv4=["192.168.100.3"], prefix=[24], virtual=False),
    ]
    st4 = network_modes_status(real_like)
    assert st4["lan"]["available"] is False
    assert st4["wifi"]["available"] is True and st4["wifi"]["ip"] == "192.168.100.3"
    assert st4["recommended_mode"] == "wifi"


def test_lanshare_offline_ui_endpoints_and_validation(tmp_path: Path, monkeypatch):
    web_dir = Path(__file__).resolve().parent.parent / "web"
    for fname in ("lanshare.html", "lanshare.css"):
        text = (web_dir / fname).read_text(encoding="utf-8")
        assert "http://" not in text and "https://" not in text and "cdn" not in text.lower()
    html = (web_dir / "lanshare.html").read_text(encoding="utf-8")
    css = (web_dir / "lanshare.css").read_text(encoding="utf-8")
    assert "applyRole" in html and "Through Same Wi-Fi" in html and "Through Direct LAN" in html
    assert "manual-ip-fold" in html and "Select File or Folder" in html
    assert "Choose Device(s) on Same Network" in html
    assert 'data-theme="light"' in html and "toggleTheme" in html
    assert '[data-theme="light"]' in css and '[data-theme="dark"]' in css

    app = create_lanshare_ui_app(base_dir=tmp_path, auto_start_rx=False)
    c = TestClient(app)
    root_resp = c.get("/")
    assert root_resp.status_code == 200
    assert "no-store" in root_resp.headers.get("cache-control", "").lower()
    assert "/static/lanshare.css?v=" in root_resp.text
    css_resp = c.get("/static/lanshare.css")
    assert css_resp.status_code == 200
    assert "no-store" in css_resp.headers.get("cache-control", "").lower()
    fav = c.get("/favicon.ico")
    assert fav.status_code == 200 and fav.headers["content-type"].startswith("image/png")

    monkeypatch.setattr(lanshare_web_app, "_open_folder_windows", lambda p: str(p))
    op = c.post("/local/lanshare/open-save")
    assert op.status_code == 200 and op.json()["ok"] is True and op.json()["path"]

    st = c.get("/local/lanshare/status")
    assert st.status_code == 200
    sj = st.json()
    assert sj["role"] == "both" and "network" in sj and "network_alert" in sj and sj.get("ui_version")
    assert isinstance(sj.get("peers"), list)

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

    # Custom user display name
    pr = c.post("/local/lanshare/profile", json={"display_name": "Alishba Laptop"})
    assert pr.status_code == 200 and pr.json()["display_name"] == "Alishba Laptop"
    assert c.get("/local/lanshare/status").json()["display_name"] == "Alishba Laptop"
    assert c.post("/local/lanshare/profile", json={"display_name": "   "}).status_code == 400

    # Peer archive / lock state, custom contact nickname & Lock PIN persistence
    ps = c.post("/local/lanshare/peer/state", json={"ip": "192.168.1.55", "hostname": "Ali", "archived": True, "locked": True, "custom_name": "Ali my son"})
    assert ps.status_code == 200 and ps.json()["peer"]["archived"] is True and ps.json()["peer"]["locked"] is True
    assert ps.json()["peer"]["hostname"] == "Ali my son" and ps.json()["peer"]["remote_name"] == "Ali"
    assert c.post("/local/lanshare/lock-pin", json={"pin": "2468"}).status_code == 200
    assert c.post("/local/lanshare/unlock", json={"pin": "2468"}).status_code == 200
    assert c.post("/local/lanshare/unlock", json={"pin": "0000"}).status_code == 403
    reloaded = TestClient(create_lanshare_ui_app(base_dir=tmp_path, auto_start_rx=False)).get("/local/lanshare/status").json()
    assert reloaded["display_name"] == "Alishba Laptop" and reloaded["has_lock_pin"] is True
    assert any(p["ip"] == "192.168.1.55" and p["hostname"] == "Ali my son" and p["online"] is False and p["archived"] and p["locked"] for p in reloaded["peers"])

    # Built-in Network LAN Setup endpoints (dry-run preview + analyze)
    ns_fw = c.post("/local/lanshare/netsetup", json={"action": "firewall", "role": "server", "dry_run": True})
    assert ns_fw.status_code == 200 and ns_fw.json()["ok"] is True
    assert "localport=9443" in ns_fw.json()["log"]

    ns_an = c.post("/local/lanshare/netsetup", json={"action": "analyze", "dry_run": True})
    assert ns_an.status_code == 200 and "Host:" in ns_an.json()["log"]


def test_lanshare_multi_device_transfer_and_chat(tmp_path: Path):
    src = tmp_path / "broadcast_pkg"
    (src / "nested").mkdir(parents=True)
    (src / "note.txt").write_bytes(b"multi-device-payload" * 400)
    (src / "nested" / "clip.bin").write_bytes(bytes(range(128)) * 300)

    rx1 = LanShareReceiver(
        save_dir=tmp_path / "rx1_save",
        history_file=tmp_path / "rx1_hist.json",
        tcp_port=_free_port(socket.SOCK_STREAM),
        udp_port=_free_port(socket.SOCK_DGRAM),
    )
    rx2 = LanShareReceiver(
        save_dir=tmp_path / "rx2_save",
        history_file=tmp_path / "rx2_hist.json",
        tcp_port=_free_port(socket.SOCK_STREAM),
        udp_port=_free_port(socket.SOCK_DGRAM),
    )
    rx1.start()
    rx2.start()
    try:
        agg_events: list[dict] = []
        res = send_path_multi(
            [("127.0.0.1", rx1.tcp_port), ("127.0.0.1", rx2.tcp_port)],
            src,
            tmp_path / "tx_multi_hist.json",
            mode="wifi",
            progress_detail_cb=lambda info: agg_events.append(dict(info)),
        )
        assert res["ok"] and res["all_ok"] and len(res["succeeded"]) == 2
        assert sha256_file(rx1.save_dir / "broadcast_pkg" / "note.txt") == sha256_file(src / "note.txt")
        assert sha256_file(rx2.save_dir / "broadcast_pkg" / "nested" / "clip.bin") == sha256_file(src / "nested" / "clip.bin")
        assert agg_events and len(agg_events[-1].get("peers", [])) == 2
        assert any(m.get("kind") == "file" and m.get("file_name") == "broadcast_pkg" for m in rx1.get_messages())

        ui_app = create_lanshare_ui_app(base_dir=tmp_path / "ui_chat", auto_start_rx=False)
        c = TestClient(ui_app)

        # Validation on /local/lanshare/chat/send
        assert c.post("/local/lanshare/chat/send", json={"target_ip": "127.0.0.1", "text": "   "}).status_code == 400
        assert c.post("/local/lanshare/chat/send", json={"target_ip": "", "text": "hello"}).status_code == 400

        chat_resp = c.post("/local/lanshare/chat/send", json={
            "targets": [{"ip": "127.0.0.1", "port": rx1.tcp_port}, {"ip": "127.0.0.1", "port": rx2.tcp_port}],
            "text": "Hey team, files incoming!",
            "reply_to": {"id": "orig1", "sender": "Peer", "text": "Ready?"},
            "mode": "wifi",
        })
        assert chat_resp.status_code == 200
        cj = chat_resp.json()
        assert cj["ok"] is True and len(cj["delivered"]) == 2 and len(cj["failed"]) == 0
        msg_id = cj["message"]["id"]
        assert rx1.get_messages()[-1]["text"] == "Hey team, files incoming!"
        assert rx1.get_messages()[-1]["reply_to"]["id"] == "orig1"
        assert rx2.get_messages()[-1]["text"] == "Hey team, files incoming!"
        assert rx1.progress["stage"] != "error" and rx2.progress["stage"] != "error"

        st = c.get("/local/lanshare/status").json()
        assert len(st["messages"]) == 1 and st["messages"][0]["text"] == "Hey team, files incoming!"

        # Edit and Delete synced to peer
        er = c.post("/local/lanshare/chat/edit", json={
            "id": msg_id, "text": "Updated message!", "targets": [{"ip": "127.0.0.1", "port": rx1.tcp_port}],
        })
        assert er.status_code == 200
        assert any(m.get("id") == msg_id and m.get("text") == "Updated message!" and m.get("edited") for m in rx1.get_messages())
        dr = c.post("/local/lanshare/chat/delete", json={
            "id": msg_id, "for_everyone": True, "targets": [{"ip": "127.0.0.1", "port": rx1.tcp_port}],
        })
        assert dr.status_code == 200
        assert not any(m.get("id") == msg_id for m in rx1.get_messages())

        # Offline voice note delivery over FT_CHAT
        voice_resp = c.post("/local/lanshare/chat/send", json={
            "targets": [{"ip": "127.0.0.1", "port": rx1.tcp_port}],
            "text": "",
            "voice_b64": "UklGRiQAAABXQVZFZm10IBAAAAABAAEARKwAAIhYAQACABAAZGF0YQAAAAA=",
            "voice_mime": "audio/wav",
            "voice_sec": 3.0,
            "mode": "wifi",
        })
        assert voice_resp.status_code == 200 and voice_resp.json()["ok"] is True
        assert rx1.get_messages()[-1]["voice_b64"] == "UklGRiQAAABXQVZFZm10IBAAAAABAAEARKwAAIhYAQACABAAZGF0YQAAAAA="
        assert rx1.get_messages()[-1]["voice_mime"] == "audio/wav"

        assert c.post("/local/lanshare/chat/clear").status_code == 200
        assert c.get("/local/lanshare/status").json()["messages"] == []
    finally:
        rx1.stop()
        rx2.stop()

    assert c.post("/local/lanshare/netsetup", json={"action": "bogus"}).status_code == 400


def test_flask_cloud_room_mobile_and_chunked_transfer():
    from lanshare.cloud_room import InMemoryCloudHub

    app = create_lanshare_ui_app(cloud_mode=True, cloud_hub=InMemoryCloudHub())
    c = TestClient(app)

    st = c.get("/local/lanshare/status")
    assert st.status_code == 200 and st.json()["cloud_mode"] is True

    mf = c.get("/manifest.json")
    assert mf.status_code == 200 and mf.json()["short_name"] == "LANShare"

    # Same-Wi-Fi auto-room by X-Forwarded-For public IP
    w1 = c.post("/api/cloud/join", json={"display_name": "Laptop"}, headers={"X-Forwarded-For": "203.0.113.5"}).json()
    w2 = c.post("/api/cloud/join", json={"display_name": "Phone"}, headers={"X-Forwarded-For": "203.0.113.5"}).json()
    assert w1["room"].startswith("WIFI-") and w1["room"] == w2["room"]

    j1 = c.post("/api/cloud/join", json={"display_name": "Desktop PC", "device_type": "desktop"}).json()
    room = j1["room"]
    cid1 = j1["client_id"]
    j2 = c.post("/api/cloud/join", json={"room": room, "display_name": "iPhone", "device_type": "mobile"}).json()
    cid2 = j2["client_id"]

    cs = c.get(f"/api/cloud/status?room={room}&client_id={cid2}").json()
    assert len(cs["peers"]) == 2

    # Cross-device rename: A renames, B sees it immediately; B's heartbeat must not revert it
    assert c.post("/api/cloud/profile", json={"room": room, "client_id": cid1, "display_name": "Alishba"}).status_code == 200
    seen_by_b = c.get(f"/api/cloud/status?room={room}&client_id={cid2}&display_name=iPhone").json()["peers"]
    assert any(p["ip"] == cid1 and p["hostname"] == "Alishba" for p in seen_by_b)
    assert c.post("/api/cloud/profile", json={"room": room, "client_id": cid2, "display_name": ""}).status_code == 400
    assert c.post("/api/cloud/profile", json={"room": room, "client_id": cid2, "display_name": "Ali my son"}).status_code == 200
    seen_by_a = c.get(f"/api/cloud/status?room={room}&client_id={cid1}&display_name=Alishba").json()["peers"]
    assert any(p["ip"] == cid2 and p["hostname"] == "Ali my son" for p in seen_by_a)

    # PWA installability: manifest icons + service worker at root scope
    mj = c.get("/manifest.json").json()
    sizes = {i["sizes"] for i in mj["icons"]}
    assert {"192x192", "512x512"} <= sizes and mj["display"] == "standalone" and mj["scope"] == "/"
    for icon in mj["icons"]:
        assert c.get(icon["src"]).status_code == 200
    sw = c.get("/sw.js")
    assert sw.status_code == 200 and "javascript" in sw.headers["Content-Type"] and "fetch" in sw.text
    assert sw.headers.get("Service-Worker-Allowed") == "/"

    m = c.post("/api/cloud/chat/send", json={"room": room, "client_id": cid1, "sender_name": "Desktop PC", "text": "Hi Mobile!"}).json()
    assert m["ok"] is True
    mid = m["message"]["id"]
    assert c.post("/api/cloud/chat/edit", json={"room": room, "id": mid, "text": "Edited Hi!"}).status_code == 200
    assert c.get(f"/api/cloud/status?room={room}&client_id={cid2}").json()["messages"][-1]["text"] == "Edited Hi!"

    payload = b"ABCD1234" * 500
    mid_pt = len(payload) // 2
    init = c.post("/api/cloud/upload/init", json={
        "room": room, "client_id": cid1, "sender_name": "Desktop PC",
        "filename": "photo.bin", "size_bytes": len(payload), "total_chunks": 2,
    }).json()
    fid = init["file_id"]
    assert c.post(f"/api/cloud/upload/chunk/{fid}/1", data=payload[mid_pt:]).status_code == 200
    assert c.post(f"/api/cloud/upload/chunk/{fid}/0", data=payload[:mid_pt]).status_code == 200
    comp = c.post(f"/api/cloud/upload/complete/{fid}", json={}).json()
    assert comp["ok"] is True and comp["message"]["download_url"] == f"/api/cloud/download/{fid}"

    dl = c.get(f"/api/cloud/download/{fid}")
    assert dl.status_code == 200 and dl.data == payload

    # Single-request direct upload (with inline file_b64 fallback for <= 512 KB)
    import io
    small_bytes = b"hello-direct-cloud-file" * 10
    du = c.post(
        "/api/cloud/upload/direct",
        data={"file": (io.BytesIO(small_bytes), "hello.txt"), "room": room, "client_id": cid1, "sender_name": "Desktop PC"},
    )
    assert du.status_code == 200
    duj = du.json()
    assert duj["ok"] is True and duj["message"]["file_name"] == "hello.txt" and duj["message"].get("file_b64")
    assert c.get(duj["message"]["download_url"]).data == small_bytes

    # WebRTC Video Call & Screen Share signaling
    sig_post = c.post("/api/rtc/signal", json={
        "room": room, "from_id": cid1, "from_name": "Desktop PC",
        "to_id": cid2, "type": "offer", "payload": {"sdp": {"type": "offer", "sdp": "v=0"}, "screen": True},
    })
    assert sig_post.status_code == 200
    cs_sig = c.get(f"/api/cloud/status?room={room}&client_id={cid2}").json()
    assert len(cs_sig["rtc_signals"]) == 1 and cs_sig["rtc_signals"][0]["type"] == "offer"
    assert c.get(f"/api/rtc/signal?room={room}&client_id={cid2}").json()["signals"] == []

    assert c.post("/api/cloud/chat/delete", json={"room": room, "id": mid}).status_code == 200
