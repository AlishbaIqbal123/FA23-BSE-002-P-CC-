from pathlib import Path
from fastapi.testclient import TestClient

from client.transfer import build_manifest, pack_batch_tar, upload_dataset
from server.api import create_app
from server.job_manager import resolve_batch_and_accum
from tools.make_fixture import make as make_fixture


def _paired_client(tmp_path: Path):
    app = create_app(data_dir=tmp_path / "srv", pairing_code="123456", start_dispatcher=False)
    client = TestClient(app)
    r = client.post("/v1/pair", json={"code": "123456", "client_id": "laptop-1"})
    assert r.status_code == 200
    token = r.json()["token"]
    return app, client, {"Authorization": f"Bearer {token}"}


def test_pairing_lockout(tmp_path):
    app = create_app(data_dir=tmp_path / "srv", pairing_code="654321", start_dispatcher=False)
    c = TestClient(app)
    for _ in range(3):
        assert c.post("/v1/pair", json={"code": "000000", "client_id": "bad"}).status_code == 403
    assert c.post("/v1/pair", json={"code": "654321", "client_id": "bad"}).status_code == 429


def test_chunked_upload_resume_and_corrupt_reject(tmp_path):
    ds_dir = tmp_path / "ds"
    make_fixture(ds_dir, images=12, classes=3, duplicates=1, corrupt=2, size=32)

    _, client, headers = _paired_client(tmp_path)
    manifest = build_manifest(ds_dir, workers=2)
    assert manifest.mode == "labeled"

    # 1. Register manifest
    r = client.post("/v1/datasets", json=manifest.model_dump(), headers=headers)
    assert r.status_code == 200
    plan = r.json()
    assert len(plan["batches"]) == 1

    # 2. Upload only chunk 0 (simulate cable pull)
    tar_bytes = pack_batch_tar(ds_dir, plan["batches"][0]["paths"])
    mid = len(tar_bytes) // 2
    c0, c1 = tar_bytes[:mid], tar_bytes[mid:]
    ds_id = plan["dataset_id"]
    assert client.put(f"/v1/datasets/{ds_id}/batches/0/chunks/0", content=c0, headers=headers).status_code == 200

    # 3. Re-register -> server reports chunk 0 already uploaded
    r2 = client.post("/v1/datasets", json=manifest.model_dump(), headers=headers)
    assert r2.json()["batches"][0]["uploaded_chunks"] == [0]

    # 4. Upload remaining chunk 1, commit, and finalize
    assert client.put(f"/v1/datasets/{ds_id}/batches/0/chunks/1", content=c1, headers=headers).status_code == 200
    assert client.post(f"/v1/datasets/{ds_id}/batches/0/commit?total_chunks=2", headers=headers).status_code == 200
    fin = client.post(f"/v1/datasets/{ds_id}/finalize", headers=headers)
    assert fin.status_code == 200
    body = fin.json()
    assert body["state"] == "READY"
    assert body["valid_count"] == 13  # 12 + 1 dup
    assert body["reject_count"] == 2  # 2 corrupt images rejected cleanly


def test_end_to_end_transfer_helper_and_job_queue(tmp_path):
    ds_dir = tmp_path / "ds2"
    make_fixture(ds_dir, images=9, classes=3, duplicates=0, corrupt=0, size=32)
    _, client, headers = _paired_client(tmp_path)
    manifest = build_manifest(ds_dir, workers=2)

    fin = upload_dataset(client, ds_dir, manifest, headers["Authorization"].split()[1], chunk_bytes=4096)
    ds_id = fin["dataset_id"]
    assert fin["valid_count"] == 9

    # Submit 2 jobs (cap=2), 3rd returns 429 QUEUE_FULL
    j1 = client.post("/v1/jobs", json={"dataset_id": ds_id, "job_name": "j1"}, headers=headers)
    j2 = client.post("/v1/jobs", json={"dataset_id": ds_id, "job_name": "j2"}, headers=headers)
    j3 = client.post("/v1/jobs", json={"dataset_id": ds_id, "job_name": "j3"}, headers=headers)
    assert j1.status_code == 200 and j2.status_code == 200 and j3.status_code == 429

    # Cancel j1
    c = client.post(f"/v1/jobs/{j1.json()['job_id']}/cancel", headers=headers)
    assert c.status_code == 200 and c.json()["state"] == "cancelled"


def test_adaptive_batching_4gb_and_8gb():
    b4, acc4 = resolve_batch_and_accum("resnet18", 224, "auto", True, 3500, True)
    b8, acc8 = resolve_batch_and_accum("resnet18", 224, 256, True, 7500, True)
    assert b4 >= 8 and acc4 == 1
    assert b8 <= 256 and acc8 >= 1
