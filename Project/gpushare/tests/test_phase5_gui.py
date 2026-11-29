import os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import socket
import time
from pathlib import Path
from PySide6.QtWidgets import QApplication

from client.app import ClientWindow
from client.worker import ClientWorker
from server.app import ServerWindow
from shared.schemas import JobConfig, Manifest, ManifestEntry
from tools.make_fixture import make as make_fixture


def _qapp():
    return QApplication.instance() or QApplication([])


def _free_tcp_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    s.bind(("127.0.0.1", 0))
    p = s.getsockname()[1]
    s.close()
    return p


def test_server_and_client_windows_instantiate(tmp_path: Path):
    app = _qapp()
    srv = ServerWindow(data_dir=tmp_path / "srv", auto_start=False)
    assert srv.tabs.count() == 4
    srv._toggle_theme()
    srv._refresh_stats()
    srv.close()

    cli = ClientWindow()
    assert cli.tabs.count() == 7
    cli._on_servers([{"hostname": "gpu-box", "ip": "192.168.50.1", "api_port": 8443,
                      "gpu_name": "RTX 3060", "vram_mb": 8192, "cuda": True, "spki_sha256": "a" * 64}])
    assert cli.srv_list.count() == 1
    cli._on_manifest(Manifest(name="ds", entries=[ManifestEntry(path="c/1.png", size=100, sha256="b" * 64, label="c")]))
    assert cli.class_table.rowCount() == 1
    cli._on_matched({
        "dataset_size": 10,
        "prediction": {"label": "c", "confidence": 0.95},
        "counts": {"exact": 1, "near_duplicate": 0, "same_class_strong": 2, "same_class_weak": 1, "total_matched": 3},
        "matches": [{"rel_path": "c/1.png", "tier": "exact", "score": 1.0}],
        "query_ms": 12.5,
    })
    assert cli.match_list.count() == 1
    cli.close()
    app.processEvents()


def test_live_client_worker_against_server_window(tmp_path: Path):
    """End-to-end check: ServerWindow (HTTPS uvicorn) + ClientWorker (pair -> upload -> train -> match -> bench)."""
    app = _qapp()
    port = _free_tcp_port()
    srv = ServerWindow(data_dir=tmp_path / "srv", port=port, auto_start=True)

    # Wait for uvicorn thread to bind
    import httpx
    for _ in range(30):
        try:
            r = httpx.get(f"https://127.0.0.1:{port}/v1/health", verify=False, timeout=1.0)
            if r.status_code == 200:
                break
        except Exception:
            app.processEvents()
            time.sleep(0.1)
    else:
        srv.stop_server()
        raise AssertionError("ServerWindow failed to start HTTPS listener")

    ds_dir = tmp_path / "ds"
    make_fixture(ds_dir, images=12, classes=3, duplicates=1, corrupt=0, size=32)

    worker = ClientWorker()
    results: dict = {}
    errors: list = []
    worker.paired.connect(lambda d: results.__setitem__("paired", d))
    worker.manifest_ready.connect(lambda m: results.__setitem__("manifest", m))
    worker.dataset_ready.connect(lambda d: results.__setitem__("dataset", d))
    worker.job_submitted.connect(lambda j: results.__setitem__("job", j))
    worker.telemetry_update.connect(lambda t: results.__setitem__("last_tel", t))
    worker.artifacts_downloaded.connect(lambda out, s: results.__setitem__("artifacts", (out, s)))
    worker.query_matched.connect(lambda q: results.__setitem__("match", q))
    worker.benchmark_done.connect(lambda b: results.__setitem__("bench", b))
    worker.error.connect(lambda title, msg: errors.append((title, msg)))

    try:
        worker.do_pair("127.0.0.1", port, srv.pairing_code, srv.fp)
        assert not errors and "paired" in results

        worker.do_scan_dataset(str(ds_dir))
        assert not errors and len(results["manifest"].entries) == 13

        worker.do_upload_dataset(str(ds_dir), results["manifest"])
        assert not errors and results["dataset"]["valid_count"] == 13

        cfg = JobConfig(dataset_id=results["dataset"]["dataset_id"], job_name="live-e2e", epochs=2, batch_size=8, device="cpu")
        worker.do_submit_job(cfg)
        assert not errors and "job" in results
        jid = results["job"]["job_id"]

        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline:
            app.processEvents()
            last = results.get("last_tel", {}).get("data", {})
            if last.get("state") == "completed":
                break
            time.sleep(0.1)
        assert results["last_tel"]["data"]["state"] == "completed"

        worker.do_download_artifacts(jid, str(tmp_path / "out"))
        assert "report" in results["artifacts"][1]

        sample = next((ds_dir / "class_00").glob("img_*.png"))
        worker.do_query_match(jid, str(sample), 0.80, 0.50, 5)
        assert results["match"]["counts"]["exact"] >= 1

        worker.do_run_benchmark(cfg)
        assert len(results["bench"]["results"]) >= 1
        assert not errors
    finally:
        srv.stop_server()
        srv.close()
