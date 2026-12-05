"""FastAPI gateway for GPUshare (HTTPS + WSS on a single port)."""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import socket
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, Header, HTTPException, Request, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, JSONResponse

from shared.constants import ALLOWED_SUBNETS, PROTOCOL_VERSION
from shared.schemas import JobConfig, Manifest, ManifestEntry, PairRequest, PairResponse
from shared.security import verify_code
from .db import Database
from .job_manager import JobManager, available_models, probe_gpu
from .prep import prepare_dataset
from .storage import DatasetStore, dataset_id_for_manifest, safe_id

LOG = logging.getLogger("gpushare.api")


def _ip_allowed(host: str | None) -> bool:
    if not host or host in ("testclient", "localhost"):
        return True
    try:
        addr = ipaddress.ip_address(host.split("%")[0])
        return any(addr in ipaddress.ip_network(net) for net in ALLOWED_SUBNETS)
    except ValueError:
        return False


def create_app(
    data_dir: Path,
    pairing_code: str,
    server_id: str = "gpushare-srv",
    spki_sha256: str = "",
    job_runner=None,
    test_handler=None,
    experiment_handler=None,
    start_dispatcher: bool = True,
) -> FastAPI:
    """Build the FastAPI application with injected state for both production and testing."""
    db = Database(data_dir / "gpushare.db")
    store = DatasetStore(data_dir)
    job_mgr = JobManager(db, runner=job_runner)
    ws_hub: dict[str, set[WebSocket]] = {}
    pair_failures: dict[str, list[float]] = {}
    manifest_cache: dict[str, dict[str, ManifestEntry]] = {}

    @asynccontextmanager
    async def lifespan(_app: FastAPI):
        if start_dispatcher:
            job_mgr.start()
        try:
            yield
        finally:
            job_mgr.stop()

    app = FastAPI(title="GPUshare API", version=PROTOCOL_VERSION, lifespan=lifespan)
    app.state.db = db
    app.state.store = store
    app.state.job_mgr = job_mgr
    app.state.ws_hub = ws_hub
    app.state.pairing_code = pairing_code
    app.state.server_id = server_id
    app.state.spki_sha256 = spki_sha256
    app.state.test_handler = test_handler
    app.state.experiment_handler = experiment_handler
    app.state.on_event = None  # optional callable(str) for live server dashboard logs
    app.state.upload_state = {
        "active": False, "dataset_id": "", "name": "", "received_bytes": 0,
        "total_bytes": 0, "remaining_bytes": 0, "percent": 0.0, "mbps": 0.0,
        "stage": "idle", "started_at": 0.0,
    }
    app.state.compress_tasks = []

    def _emit_event(msg: str) -> None:
        cb = app.state.on_event
        if cb:
            try:
                cb(msg)
            except Exception:  # noqa: BLE001
                pass

    @app.middleware("http")
    async def subnet_guard(request: Request, call_next):
        client_host = request.client.host if request.client else None
        if not _ip_allowed(client_host):
            return JSONResponse(status_code=403, content={"code": "FORBIDDEN_SUBNET", "detail": "LAN only"})
        return await call_next(request)

    def require_auth(authorization: str | None = Header(default=None)) -> str:
        if not authorization or not authorization.startswith("Bearer "):
            raise HTTPException(status_code=401, detail="Missing bearer token")
        token = authorization[7:].strip()
        client_id = db.get_token_client(token)
        if not client_id:
            raise HTTPException(status_code=401, detail="Invalid or expired token")
        return client_id

    # -- discovery / pairing -----------------------------------------------
    @app.get("/v1/health")
    def health():
        caps = probe_gpu()
        jobs = db.list_jobs()
        return {
            "status": "ok",
            "protocol": PROTOCOL_VERSION,
            "server_id": server_id,
            "hostname": socket.gethostname(),
            "queue_depth": sum(1 for j in jobs if j["state"] == "queued"),
            "active_jobs": sum(1 for j in jobs if j["state"] == "training"),
            **caps,
        }

    @app.get("/v1/handshake")
    def handshake():
        return {
            "server_id": server_id,
            "protocol": PROTOCOL_VERSION,
            "hostname": socket.gethostname(),
            "cert_spki": spki_sha256,
        }

    @app.post("/v1/pair", response_model=PairResponse)
    def pair(req: PairRequest, request: Request):
        ip = request.client.host if request.client else "unknown"
        now = time.time()
        recent = [t for t in pair_failures.get(ip, []) if now - t < 60.0]
        pair_failures[ip] = recent
        if len(recent) >= 3:
            raise HTTPException(status_code=429, detail="Too many pairing attempts; locked for 60s")
        if not verify_code(app.state.pairing_code, req.code):
            recent.append(now)
            raise HTTPException(status_code=403, detail="Invalid 6-digit pairing code")

        from shared.security import new_token
        tok = new_token()
        exp = db.save_token(tok, req.client_id)
        caps = probe_gpu()
        _emit_event(f"Client paired: {req.client_id} ({ip})")
        return PairResponse(
            token=tok,
            expires_at=time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(exp)),
            server_id=server_id,
            gpu_name=caps["gpu_name"],
            vram_mb=caps["vram_total_mb"],
            cuda=caps["cuda"],
        )

    @app.get("/v1/devices")
    def devices(_client: str = Depends(require_auth)):
        caps = probe_gpu()
        caps["models"] = available_models(caps["vram_total_mb"], caps["cuda"])
        return caps

    # -- datasets & resumable chunked upload -------------------------------
    @app.post("/v1/datasets")
    def register_dataset(manifest: Manifest, _client: str = Depends(require_auth)):
        if not manifest.entries:
            raise HTTPException(status_code=400, detail="EMPTY_DATASET")
        ds_id = dataset_id_for_manifest(manifest)
        plan, accepted = store.build_transfer_plan(ds_id, manifest)
        manifest_cache[ds_id] = {e.path: e for e in accepted}

        class_counts: dict[str, int] = {}
        for e in accepted:
            if e.label:
                class_counts[e.label] = class_counts.get(e.label, 0) + 1

        existing = db.get_dataset(ds_id)
        if existing and existing["state"] == "READY" and plan.already_ready:
            return plan.model_dump()

        saved_batches = {b["batch_index"]: b for b in db.get_upload_batches(ds_id)}
        db.upsert_dataset(
            dataset_id=ds_id,
            root_label=manifest.name,
            manifest_sha256=ds_id,
            image_count=len(accepted),
            label_mode=manifest.mode,
            classes=class_counts,
            state="REGISTERED" if not plan.already_ready else "TRANSFERRED",
        )
        db.insert_images(ds_id, [e.model_dump() for e in accepted])
        batch_rows = []
        for b in plan.batches:
            prev = saved_batches.get(b.batch_index)
            if prev and prev["paths"] == b.paths:
                b.uploaded_chunks = prev["uploaded_chunks"]
                b.committed = prev["committed"]
            row = b.model_dump()
            row["chunks_json"] = json.dumps(b.uploaded_chunks)
            batch_rows.append(row)
        db.save_upload_batches(ds_id, batch_rows)
        total_b = sum(b.total_bytes for b in plan.batches)
        app.state.upload_state.update({
            "active": not plan.already_ready, "dataset_id": ds_id, "name": manifest.name,
            "received_bytes": 0, "total_bytes": total_b, "remaining_bytes": total_b,
            "percent": 100.0 if plan.already_ready else 0.0, "mbps": 0.0,
            "stage": "ready" if plan.already_ready else "uploading", "started_at": time.perf_counter(),
        })
        _emit_event(f"Dataset registered: {manifest.name} ({len(accepted)} images, {total_b/(1024*1024):.1f} MB)")
        return plan.model_dump()

    @app.put("/v1/datasets/{dataset_id}/batches/{batch_idx}/chunks/{chunk_idx}")
    async def upload_chunk(
        dataset_id: str,
        batch_idx: int,
        chunk_idx: int,
        request: Request,
        x_chunk_sha256: str | None = Header(default=None),
        _client: str = Depends(require_auth),
    ):
        ds_id = safe_id(dataset_id)
        if not db.get_dataset(ds_id):
            raise HTTPException(status_code=404, detail="Dataset not found")
        raw = await request.body()
        try:
            store.write_chunk(ds_id, batch_idx, chunk_idx, raw, expected_sha256=x_chunk_sha256)
        except ValueError as exc:
            code = 413 if "CHUNK_TOO_LARGE" in str(exc) else 422
            raise HTTPException(status_code=code, detail=str(exc)) from exc
        chunks = db.record_chunk(ds_id, batch_idx, chunk_idx)
        us = app.state.upload_state
        if us.get("dataset_id") == ds_id:
            us["received_bytes"] = min(us["total_bytes"], us["received_bytes"] + len(raw))
            us["remaining_bytes"] = max(0, us["total_bytes"] - us["received_bytes"])
            us["percent"] = round(100.0 * us["received_bytes"] / max(1, us["total_bytes"]), 1)
            dt = max(1e-3, time.perf_counter() - (us.get("started_at") or time.perf_counter()))
            us["mbps"] = round((us["received_bytes"] / (1024 * 1024)) / dt, 2)
        return {"dataset_id": ds_id, "batch_index": batch_idx, "chunk_index": chunk_idx, "uploaded_chunks": chunks}

    @app.post("/v1/datasets/{dataset_id}/batches/{batch_idx}/commit")
    def commit_batch(
        dataset_id: str,
        batch_idx: int,
        total_chunks: int,
        _client: str = Depends(require_auth),
    ):
        ds_id = safe_id(dataset_id)
        entries = manifest_cache.get(ds_id)
        if entries is None:
            rows = db.list_images(ds_id, valid_only=False)
            entries = {
                r["rel_path"]: ManifestEntry(path=r["rel_path"], size=r["size"], sha256=r["sha256"], label=r["label"] or None)
                for r in rows
            }
            manifest_cache[ds_id] = entries
        try:
            committed = store.commit_batch(ds_id, batch_idx, total_chunks, entries)
        except FileNotFoundError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        db.mark_batch_committed(ds_id, batch_idx)
        return {"dataset_id": ds_id, "batch_index": batch_idx, "committed_files": len(committed)}

    @app.post("/v1/datasets/{dataset_id}/finalize")
    def finalize_dataset(dataset_id: str, workers: int = 4, _client: str = Depends(require_auth)):
        ds_id = safe_id(dataset_id)
        if not db.get_dataset(ds_id):
            raise HTTPException(status_code=404, detail="Dataset not found")
        app.state.upload_state["stage"] = "preparing"
        summary = prepare_dataset(db, store, ds_id, workers=workers)
        app.state.upload_state.update({"active": False, "percent": 100.0, "remaining_bytes": 0, "stage": "ready"})
        _emit_event(f"Dataset ready: {ds_id} ({summary['valid_count']} valid, {summary['reject_count']} rejected)")
        if summary["valid_count"] == 0:
            raise HTTPException(status_code=422, detail="EMPTY_DATASET: no valid images after decode")
        return summary

    @app.get("/v1/datasets/{dataset_id}")
    def get_dataset(dataset_id: str, _client: str = Depends(require_auth)):
        ds = db.get_dataset(safe_id(dataset_id))
        if not ds:
            raise HTTPException(status_code=404, detail="Dataset not found")
        ds["classes"] = json.loads(ds.pop("classes_json"))
        return ds

    @app.delete("/v1/datasets/{dataset_id}")
    def delete_dataset(dataset_id: str, _client: str = Depends(require_auth)):
        ds_id = safe_id(dataset_id)
        db.delete_dataset(ds_id)
        store.delete_dataset_files(ds_id)
        manifest_cache.pop(ds_id, None)
        return {"deleted": ds_id}

    # -- jobs & queue ------------------------------------------------------
    @app.post("/v1/jobs")
    def submit_job(cfg: JobConfig, client_id: str = Depends(require_auth)):
        try:
            job = job_mgr.submit(cfg, client_id=client_id)
            _emit_event(f"Job queued: {job['job_id']} ({cfg.model}, {cfg.epochs} epochs) by {client_id}")
            return job
        except OverflowError as exc:
            raise HTTPException(status_code=429, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/v1/jobs")
    def list_jobs(_client: str = Depends(require_auth)):
        return [job_mgr.job_status(j["job_id"]) for j in db.list_jobs()]

    @app.get("/v1/jobs/{job_id}")
    def get_job(job_id: str, _client: str = Depends(require_auth)):
        try:
            jid = safe_id(job_id)
            status = job_mgr.job_status(jid)
            snap_p = store.job_dir(jid) / "telemetry.json"
            if snap_p.exists():
                try:
                    status["telemetry"] = json.loads(snap_p.read_text(encoding="utf-8"))
                except Exception:  # noqa: BLE001
                    pass
            if status.get("state") == "completed":
                tel = status.setdefault("telemetry", {})
                if not tel.get("metrics"):
                    mp = store.job_dir(jid) / "artifacts" / "metrics.json"
                    if mp.exists():
                        try:
                            tel["metrics"] = json.loads(mp.read_text(encoding="utf-8"))
                        except Exception:  # noqa: BLE001
                            pass
            return status
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Job not found") from exc

    @app.post("/v1/jobs/{job_id}/pause")
    def pause_job(job_id: str, _client: str = Depends(require_auth)):
        try:
            return job_mgr.pause(safe_id(job_id))
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Job not found") from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/v1/jobs/{job_id}/resume")
    def resume_job(job_id: str, _client: str = Depends(require_auth)):
        try:
            return job_mgr.resume(safe_id(job_id))
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Job not found") from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.post("/v1/jobs/{job_id}/cancel")
    def cancel_job(job_id: str, _client: str = Depends(require_auth)):
        try:
            return job_mgr.cancel(safe_id(job_id))
        except KeyError as exc:
            raise HTTPException(status_code=404, detail="Job not found") from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc

    @app.get("/v1/jobs/{job_id}/artifacts")
    def list_artifacts(job_id: str, _client: str = Depends(require_auth)):
        return db.get_artifacts(safe_id(job_id))

    @app.get("/v1/jobs/{job_id}/artifacts/{kind}")
    def download_artifact(job_id: str, kind: str, _client: str = Depends(require_auth)):
        arts = {a["kind"]: a for a in db.get_artifacts(safe_id(job_id))}
        art = arts.get(kind)
        if not art or not Path(art["path"]).exists():
            raise HTTPException(status_code=404, detail="Artifact not found")
        return FileResponse(art["path"], filename=Path(art["path"]).name)

    @app.websocket("/v1/jobs/{job_id}/events")
    async def job_events(ws: WebSocket, job_id: str):
        await ws.accept()
        jid = safe_id(job_id)
        ws_hub.setdefault(jid, set()).add(ws)
        try:
            while True:
                # Keep socket open; client may send ping frames.
                await asyncio.sleep(0.5)
        except WebSocketDisconnect:
            pass
        finally:
            ws_hub.get(jid, set()).discard(ws)

    # -- Phase 4 & Phase 6 hooks (test/match & experiments) ----------------
    @app.post("/v1/test")
    async def run_test(
        job_id: str,
        file: UploadFile,
        top_k: int = 10,
        tau_high: float = 0.82,
        tau_low: float = 0.65,
        _client: str = Depends(require_auth),
    ):
        if app.state.test_handler is None:
            raise HTTPException(status_code=501, detail="Test/retrieval engine not configured")
        raw = await file.read()
        return app.state.test_handler(safe_id(job_id), file.filename or "query.jpg", raw, top_k, tau_high, tau_low)

    @app.post("/v1/experiments")
    def run_experiment(cfg: JobConfig, _client: str = Depends(require_auth)):
        if app.state.experiment_handler is None:
            raise HTTPException(status_code=501, detail="Benchmark runner not configured")
        return app.state.experiment_handler(cfg)

    @app.get("/v1/experiments")
    def list_experiments(_client: str = Depends(require_auth)):
        return db.list_experiments()

    # -- Remote File / Video Compression Offload ---------------------------
    @app.post("/v1/compress/run")
    async def compress_run(
        file: UploadFile,
        mode: str = "auto",
        _client: str = Depends(require_auth),
    ):
        import uuid
        from server.compress import compress_file

        task_id = f"cmp-{uuid.uuid4().hex[:8]}"
        comp_root = store.root / "compress" / task_id
        comp_root.mkdir(parents=True, exist_ok=True)
        safe_name = Path(file.filename or "upload.bin").name
        src_path = comp_root / safe_name
        raw = await file.read()
        src_path.write_bytes(raw)
        _emit_event(f"Compression task {task_id}: received {safe_name} ({len(raw)} bytes, mode={mode})")
        res = compress_file(src_path, comp_root / "out", mode=mode)
        record = {
            "task_id": task_id,
            "filename": safe_name,
            "out_name": res["out_name"],
            "out_path": str(res["out_path"]),
            "original_bytes": res["original_bytes"],
            "compressed_bytes": res["compressed_bytes"],
            "reduction_pct": res["reduction_pct"],
            "sha256": res["sha256"],
            "method": res["method"],
            "created_at": time.time(),
        }
        app.state.compress_tasks.append(record)
        _emit_event(
            f"Compression task {task_id} done ({res['method']}): "
            f"{res['original_bytes']} -> {res['compressed_bytes']} bytes ({res['reduction_pct']}% saved)"
        )
        return {k: v for k, v in record.items() if k != "out_path"}

    @app.get("/v1/compress/{task_id}/download")
    def compress_download(task_id: str, _client: str = Depends(require_auth)):
        tid = safe_id(task_id)
        for t in app.state.compress_tasks:
            if t["task_id"] == tid:
                p = Path(t["out_path"])
                if p.is_file():
                    return FileResponse(p, filename=p.name)
        raise HTTPException(status_code=404, detail="Compressed artifact not found")

    return app
