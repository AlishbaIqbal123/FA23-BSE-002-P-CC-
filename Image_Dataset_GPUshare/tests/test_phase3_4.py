import time
from pathlib import Path

from fastapi.testclient import TestClient

from client.transfer import build_manifest, upload_dataset
from server.runtime import build_server_app
from tools.make_fixture import make as make_fixture


def _wait_for_job(client: TestClient, job_id: str, headers: dict, target=("completed", "failed", "cancelled"), timeout: float = 60.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        r = client.get(f"/v1/jobs/{job_id}", headers=headers)
        assert r.status_code == 200
        data = r.json()
        if data["state"] in target:
            return data
        time.sleep(0.1)
    raise AssertionError(f"Job {job_id} did not reach {target} within {timeout}s")


def test_e2e_train_artifacts_retrieval_and_benchmark(tmp_path: Path):
    ds_dir = tmp_path / "flowers"
    make_fixture(ds_dir, images=24, classes=3, duplicates=2, corrupt=1, size=48)

    app = build_server_app(data_dir=tmp_path / "srv", pairing_code="112233", start_dispatcher=True)
    with TestClient(app) as client:
        tok = client.post("/v1/pair", json={"code": "112233", "client_id": "c1"}).json()["token"]
        headers = {"Authorization": f"Bearer {tok}"}

        manifest = build_manifest(ds_dir, workers=2)
        fin = upload_dataset(client, ds_dir, manifest, tok, chunk_bytes=16384)
        ds_id = fin["dataset_id"]
        assert fin["valid_count"] == 26  # 24 + 2 duplicates
        assert fin["reject_count"] == 1

        # Submit training job
        sub = client.post("/v1/jobs", json={
            "dataset_id": ds_id,
            "job_name": "flowers-test",
            "model": "resnet18",
            "epochs": 3,
            "batch_size": 8,
            "device": "cpu",
        }, headers=headers)
        assert sub.status_code == 200
        job_id = sub.json()["job_id"]

        done = _wait_for_job(client, job_id, headers)
        assert done["state"] == "completed", done.get("error")
        assert len(done["epochs"]) == 3
        assert done.get("telemetry", {}).get("percent") == 100.0
        assert done.get("telemetry", {}).get("images_trained", 0) > 0
        tel = done["telemetry"]
        assert tel["metrics"]["accuracy"] is not None and tel["metrics"]["backend"]
        assert tel["viz"]["feature_acts"] and len(tel["viz"]["probs"]) == len(tel["viz"]["classes"])

        kinds = {a["kind"] for a in done["artifacts"]}
        assert {"metrics", "history", "curves", "confusion", "report", "package", "model.pt"}.issubset(kinds)

        # Download report.pdf & package.zip
        pdf = client.get(f"/v1/jobs/{job_id}/artifacts/report", headers=headers)
        assert pdf.status_code == 200 and pdf.content.startswith(b"%PDF")

        # Phase 4: Query Image Matching ("how many" and "which")
        sample_img = next((ds_dir / "class_00").glob("img_*.png"))
        with sample_img.open("rb") as f:
            q_resp = client.post(
                "/v1/test",
                params={"job_id": job_id, "top_k": 5, "tau_high": 0.80, "tau_low": 0.50},
                files={"file": (sample_img.name, f, "image/png")},
                headers=headers,
            )
        assert q_resp.status_code == 200
        q = q_resp.json()
        assert q["dataset_size"] == 26
        assert q["decision"] == "MATCH_FOUND"
        assert q["counts"]["exact"] >= 1
        assert q["counts"]["total_matched"] >= 1
        assert any(m["rel_path"].endswith(sample_img.name) for m in q["matches"])

        # Phase 6: CPU vs GPU Benchmark Probe
        exp = client.post("/v1/experiments", json={"dataset_id": ds_id, "epochs": 2, "batch_size": 8}, headers=headers)
        assert exp.status_code == 200
        exp_data = exp.json()
        assert len(exp_data["results"]) >= 1
        assert Path(exp_data["chart_path"]).exists()


def test_unlabeled_flat_images_folder_train_and_match(tmp_path: Path):
    ds_dir = tmp_path / "images"
    make_fixture(ds_dir, images=12, classes=3, duplicates=2, corrupt=0, unlabeled=True, size=48)

    app = build_server_app(data_dir=tmp_path / "srv", pairing_code="445566", start_dispatcher=True)
    with TestClient(app) as client:
        tok = client.post("/v1/pair", json={"code": "445566", "client_id": "laptop"}).json()["token"]
        headers = {"Authorization": f"Bearer {tok}"}

        manifest = build_manifest(ds_dir, workers=2)
        assert manifest.mode == "unlabeled"
        fin = upload_dataset(client, ds_dir, manifest, tok, chunk_bytes=16384)
        ds_id = fin["dataset_id"]
        assert fin["valid_count"] == 14

        sub = client.post("/v1/jobs", json={
            "dataset_id": ds_id, "job_name": "unlabeled-cnn", "epochs": 2, "batch_size": 8, "device": "gpu"
        }, headers=headers)
        assert sub.status_code == 200
        done = _wait_for_job(client, sub.json()["job_id"], headers)
        assert done["state"] == "completed"

        sample_img = next(ds_dir.glob("img_*.png"))
        with sample_img.open("rb") as f:
            q = client.post(
                "/v1/test",
                params={"job_id": done["job_id"], "top_k": 10, "tau_high": 0.80, "tau_low": 0.50},
                files={"file": (sample_img.name, f, "image/png")},
                headers=headers,
            ).json()
        assert q["dataset_size"] == 14
        assert q["counts"]["total_matched"] >= 1
        assert any(m["rel_path"] == sample_img.name for m in q["matches"])
