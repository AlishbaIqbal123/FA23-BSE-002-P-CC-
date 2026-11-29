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


def test_corner_compression_ui_present():
    web = Path(__file__).resolve().parent.parent / "web"
    cli_html = (web / "client.html").read_text(encoding="utf-8")
    srv_html = (web / "server.html").read_text(encoding="utf-8")
    assert "corner-trigger" in cli_html and "cmp-modal" in cli_html
    assert "corner-trigger" in srv_html and "srv-cmp-modal" in srv_html


def test_neuron_graph_and_results_ui_present(tmp_path: Path):
    web = Path(__file__).resolve().parent.parent / "web"
    js = (web / "netviz.js").read_text(encoding="utf-8")
    assert "NetViz" in js and "http://" not in js and "https://" not in js
    cli_html = (web / "client.html").read_text(encoding="utf-8")
    srv_html = (web / "server.html").read_text(encoding="utf-8")
    for needle in ("net-canvas", "loadResultsFor", "refreshJobList", "renderTransfer", "netviz.js"):
        assert needle in cli_html
    for needle in ("srv-net", "rx-ring", "netviz.js"):
        assert needle in srv_html
    host = ServerHost(data_dir=tmp_path / "srv")
    assert TestClient(create_server_ui_app(host)).get("/static/netviz.js").status_code == 200
    assert TestClient(create_client_ui_app()).get("/static/netviz.js").status_code == 200


def test_results_download_and_remote_compression_flow(tmp_path: Path):
    from client.web_app import ClientState
    from server.api import create_app

    api_app = create_app(
        data_dir=tmp_path / "srv",
        pairing_code="123456",
        server_id="srv-test",
        spki_sha256="deadbeef",
        start_dispatcher=False,
    )
    db = api_app.state.db
    store = api_app.state.store
    api_client = TestClient(api_app)
    pair = api_client.post("/v1/pair", json={"code": "123456", "client_id": "test-cli"})
    assert pair.status_code == 200
    token = pair.json()["token"]

    # Seed a completed job with report.pdf and metrics.json artifacts
    job_id = "job-res1"
    db.create_job(job_id, "ds-1", "run1", '{"model":"resnet18","epochs":1}', "completed", "test-cli", 8, 1)
    jdir = store.job_dir(job_id)
    jdir.mkdir(parents=True, exist_ok=True)
    (jdir / "report.pdf").write_bytes(b"%PDF-1.4\n%test\n")
    (jdir / "metrics.json").write_text(
        '{"accuracy":0.91,"top5_accuracy":1.0,"macro_f1":0.90,"backend":"torch-cpu"}',
        encoding="utf-8",
    )
    db.save_artifact(job_id, "report", str(jdir / "report.pdf"), 15, "abc")
    db.save_artifact(job_id, "metrics", str(jdir / "metrics.json"), 72, "def")

    st = ClientState()
    st.http = api_client
    st.token = token
    st.results_root = tmp_path / "results"
    cli_ui = create_client_ui_app(st)
    cc = TestClient(cli_ui)

    dl = cc.post(f"/local/job/{job_id}/download")
    assert dl.status_code == 200
    data = dl.json()
    assert data["metrics"]["accuracy"] == 0.91
    assert data["metrics"]["backend"] == "torch-cpu"
    assert "report" in data["saved"]

    pdf_resp = cc.get(f"/local/job/{job_id}/file/report")
    assert pdf_resp.status_code == 200
    assert pdf_resp.content.startswith(b"%PDF-1.4")

    # Model download uses the server's real artifact kind name ("model.pt")
    (jdir / "model.pt").write_bytes(b"MODELBYTES")
    db.save_artifact(job_id, "model.pt", str(jdir / "model.pt"), 10, "ghi")
    model_resp = cc.get(f"/local/job/{job_id}/file/model")
    assert model_resp.status_code == 200 and model_resp.content == b"MODELBYTES"

    jobs = cc.get("/local/jobs")
    assert jobs.status_code == 200 and jobs.json()[0]["job_id"] == job_id

    # End-to-end compression offload (Client -> Server -> Client)
    sample_bytes = (b"GPUshare compression test payload! " * 200)
    cmp_resp = cc.post(
        "/local/compress?mode=zip",
        files={"file": ("sample_log.txt", sample_bytes, "text/plain")},
    )
    assert cmp_resp.status_code == 200
    cd = cmp_resp.json()
    assert cd["sha256_verified"] is True
    assert cd["compressed_bytes"] < cd["original_bytes"]
    assert Path(cd["local_path"]).is_file()

    local_dl = cc.get(f"/local/compress/download/{cd['out_name']}")
    assert local_dl.status_code == 200
    assert len(local_dl.content) == cd["compressed_bytes"]
