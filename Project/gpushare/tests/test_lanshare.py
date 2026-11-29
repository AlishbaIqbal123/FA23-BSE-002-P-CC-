import socket
from pathlib import Path
from fastapi.testclient import TestClient

from lanshare.engine import LanShareReceiver, read_history, send_path
from lanshare.protocol import discover_peers, sha256_file
from lanshare.web_app import create_lanshare_ui_app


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

        # 1. Raw folder transfer preserving nested structure + SHA-256
        res = send_path("127.0.0.1", src, hist_tx, port=tcp_p, compress=False)
        assert res["ok"] and res["files"] == 2
        assert sha256_file(save_dir / "my_folder" / "a.txt") == sha256_file(src / "a.txt")
        assert sha256_file(save_dir / "my_folder" / "sub" / "deep" / "b.bin") == sha256_file(src / "sub" / "deep" / "b.bin")

        # 2. Bulk compressed zip folder transfer
        save_dir2 = tmp_path / "recv2"
        rx.save_dir = save_dir2
        res_zip = send_path("127.0.0.1", src, hist_tx, port=tcp_p, compress=True)
        assert res_zip["ok"] and res_zip["files"] == 2
        assert sha256_file(save_dir2 / "my_folder" / "sub" / "deep" / "b.bin") == sha256_file(src / "sub" / "deep" / "b.bin")

        assert len(read_history(hist_tx)) == 2
        assert len(read_history(hist_rx)) == 2
    finally:
        rx.stop()


def test_lanshare_offline_ui_endpoints(tmp_path: Path):
    text = (Path(__file__).resolve().parent.parent / "web" / "lanshare.html").read_text(encoding="utf-8")
    assert "http://" not in text and "https://" not in text and "cdn" not in text.lower()
    assert "applyRole" in text

    app = create_lanshare_ui_app(base_dir=tmp_path, auto_start_rx=False)
    c = TestClient(app)
    assert c.get("/").status_code == 200
    st = c.get("/local/lanshare/status")
    assert st.status_code == 200 and st.json()["role"] == "both"

    cli_app = create_lanshare_ui_app(base_dir=tmp_path / "cli", auto_start_rx=None, role="client")
    cs = TestClient(cli_app).get("/local/lanshare/status").json()
    assert cs["role"] == "client" and cs["receiver_running"] is False

    srv_app = create_lanshare_ui_app(base_dir=tmp_path / "srv", auto_start_rx=False, role="server")
    assert TestClient(srv_app).get("/local/lanshare/status").json()["role"] == "server"
