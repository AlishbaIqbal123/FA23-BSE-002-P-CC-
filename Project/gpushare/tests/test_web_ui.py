from pathlib import Path
from fastapi.testclient import TestClient

from client.web_app import create_client_ui_app
from server.web_app import ServerHost, create_server_ui_app
from tools.make_fixture import make as make_fixture


def test_offline_html_css_assets_have_no_external_urls():
    web = Path(__file__).resolve().parent.parent / "web"
    for name in ("server.html", "client.html", "styles.css"):
        text = (web / name).read_text(encoding="utf-8")
        assert "http://" not in text and "https://" not in text and "cdn" not in text.lower()


def test_server_and_client_web_ui_endpoints(tmp_path: Path):
    host = ServerHost(data_dir=tmp_path / "srv")
    srv_ui = create_server_ui_app(host)
    sc = TestClient(srv_ui)
    assert sc.get("/").status_code == 200
    assert sc.get("/static/styles.css").status_code == 200
    st = sc.get("/local/status")
    assert st.status_code == 200
    assert len(st.json()["pairing_code"]) == 6

    ds_dir = tmp_path / "ds"
    make_fixture(ds_dir, images=6, classes=2, duplicates=0, corrupt=0, size=32)
    cli_ui = create_client_ui_app()
    cc = TestClient(cli_ui)
    assert cc.get("/").status_code == 200
    assert cc.get("/static/styles.css").status_code == 200
    scan = cc.post("/local/scan", json={"path": str(ds_dir)})
    assert scan.status_code == 200
    assert scan.json()["count"] == 6
