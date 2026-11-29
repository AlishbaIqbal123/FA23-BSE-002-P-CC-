"""GPUshare Client (HTML/CSS/JS Studio served locally on 127.0.0.1:8445).

    python client/web_app.py [--ui-port 8445] [--no-browser]
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import httpx
import uvicorn
from fastapi import FastAPI, HTTPException, UploadFile
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from client.transfer import build_manifest, upload_dataset
import time
from shared import constants as C
from shared.discovery import discover
from shared.schemas import JobConfig, Manifest
from shared.web_launcher import open_app_window, web_dir


class PairBody(BaseModel):
    host: str
    port: int
    code: str
    spki: str = ""


class ScanBody(BaseModel):
    path: str


class ClientState:
    def __init__(self) -> None:
        self.http: httpx.Client | None = None
        self.token: str = ""
        self.host: str = ""
        self.port: int = C.API_PORT
        self.folder: Path | None = None
        self.manifest: Manifest | None = None
        self.results_root: Path = (Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else ROOT) / "results"
        self.upload_status: dict[str, Any] = {
            "active": False, "state": "idle", "percent": 0.0, "sent_bytes": 0,
            "total_bytes": 0, "remaining_bytes": 0, "mbps": 0.0, "eta_s": 0,
            "result": None, "error": "",
        }

    def headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}"} if self.token else {}


def _pick_folder_windows() -> str:
    if os.name != "nt":
        return ""
    ps = (
        "Add-Type -AssemblyName System.Windows.Forms; "
        "$d = New-Object System.Windows.Forms.FolderBrowserDialog; "
        "$d.Description = 'Select your images/ dataset folder'; "
        "if ($d.ShowDialog() -eq 'OK') { $d.SelectedPath }"
    )
    proc = subprocess.run(["powershell", "-NoProfile", "-STA", "-Command", ps], capture_output=True, text=True)
    return (proc.stdout or "").strip()


def create_client_ui_app(state: ClientState | None = None) -> FastAPI:
    st = state or ClientState()
    ui = FastAPI(title="GPUshare Client UI")
    wdir = web_dir()
    ui.mount("/static", StaticFiles(directory=str(wdir)), name="static")

    @ui.get("/")
    def index():
        return FileResponse(wdir / "client.html")

    @ui.get("/local/discover")
    def local_discover():
        return [f.model_dump() for f in discover(timeout=2.0)]

    @ui.post("/local/pair")
    def local_pair(body: PairBody):
        url = f"https://{body.host}:{body.port}"
        client = httpx.Client(base_url=url, verify=False, timeout=30.0)
        hs = client.get("/v1/handshake").json()
        if body.spki and hs.get("cert_spki") and hs["cert_spki"] != body.spki:
            raise HTTPException(status_code=403, detail="TLS SPKI fingerprint mismatch")
        r = client.post("/v1/pair", json={"code": body.code, "client_id": socket.gethostname()})
        if r.status_code != 200:
            raise HTTPException(status_code=r.status_code, detail=r.json().get("detail", r.text))
        data = r.json()
        st.http = client
        st.token = data["token"]
        st.host = body.host
        st.port = body.port
        return {**data, "host": body.host, "port": body.port}

    @ui.post("/local/pick-folder")
    def pick_folder():
        return {"path": _pick_folder_windows()}

    @ui.post("/local/scan")
    def scan(body: ScanBody):
        p = Path(body.path)
        if not p.is_dir():
            raise HTTPException(status_code=400, detail=f"Folder not found: {body.path}")
        m = build_manifest(p, workers=4)
        st.folder = p
        st.manifest = m
        counts: dict[str, int] = {}
        for e in m.entries:
            k = e.label or "_unlabeled"
            counts[k] = counts.get(k, 0) + 1
        return {"count": len(m.entries), "total_bytes": m.total_bytes, "mode": m.mode, "classes": counts}

    @ui.post("/local/upload")
    def upload():
        if not st.http or not st.folder or not st.manifest:
            raise HTTPException(status_code=400, detail="Pair with server and scan a dataset first")
        if st.upload_status["active"]:
            return st.upload_status
        total_b = max(1, st.manifest.total_bytes)
        st.upload_status = {
            "active": True, "state": "uploading", "percent": 0.0, "sent_bytes": 0,
            "total_bytes": total_b, "remaining_bytes": total_b, "mbps": 0.0, "eta_s": 0,
            "result": None, "error": "",
        }
        t0 = time.perf_counter()

        def _bg() -> None:
            try:
                def _prog(done: int, total: int) -> None:
                    dt = max(1e-3, time.perf_counter() - t0)
                    mbps = (done / 1048576) / dt
                    rem = max(0, total - done)
                    eta = int(rem / max(1.0, done / dt)) if done > 0 else 0
                    st.upload_status.update({
                        "sent_bytes": done, "total_bytes": total, "remaining_bytes": rem,
                        "percent": round(100.0 * done / max(1, total), 1),
                        "mbps": round(mbps, 2), "eta_s": eta,
                    })

                res = upload_dataset(st.http, st.folder, st.manifest, st.token, progress_cb=_prog)
                st.upload_status.update({
                    "active": False, "state": "ready", "percent": 100.0,
                    "sent_bytes": total_b, "remaining_bytes": 0, "eta_s": 0, "result": res,
                })
            except Exception as exc:  # noqa: BLE001
                st.upload_status.update({"active": False, "state": "error", "error": str(exc)})

        threading.Thread(target=_bg, daemon=True).start()
        return st.upload_status

    @ui.get("/local/upload/status")
    def upload_status():
        return st.upload_status

    @ui.post("/local/submit")
    def submit(cfg: JobConfig):
        if not st.http:
            raise HTTPException(status_code=400, detail="Not paired")
        r = st.http.post("/v1/jobs", json=cfg.model_dump(), headers=st.headers())
        if r.status_code != 200:
            raise HTTPException(status_code=r.status_code, detail=r.json().get("detail", r.text))
        return r.json()

    @ui.get("/local/job/{job_id}")
    def get_job(job_id: str):
        if not st.http:
            raise HTTPException(status_code=400, detail="Not paired")
        r = st.http.get(f"/v1/jobs/{job_id}", headers=st.headers())
        return r.json()

    @ui.post("/local/job/{job_id}/download")
    def download(job_id: str):
        if not st.http:
            raise HTTPException(status_code=400, detail="Not paired")
        out_dir = st.results_root / job_id
        out_dir.mkdir(parents=True, exist_ok=True)
        arts_resp = st.http.get(f"/v1/jobs/{job_id}/artifacts", headers=st.headers())
        if arts_resp.status_code != 200:
            raise HTTPException(status_code=arts_resp.status_code, detail=arts_resp.text)
        arts = arts_resp.json()
        saved: dict[str, str] = {}
        metrics = None
        for a in arts:
            resp = st.http.get(f"/v1/jobs/{job_id}/artifacts/{a['kind']}", headers=st.headers())
            if resp.status_code == 200:
                p = out_dir / Path(a["path"]).name
                p.write_bytes(resp.content)
                saved[a["kind"]] = str(p)
                if a["kind"] == "metrics":
                    try:
                        metrics = json.loads(resp.content.decode("utf-8"))
                    except Exception:
                        pass
        if metrics is None:
            jr = st.http.get(f"/v1/jobs/{job_id}", headers=st.headers())
            if jr.status_code == 200:
                metrics = (jr.json().get("telemetry") or {}).get("metrics")
        return {
            "out_dir": str(out_dir),
            "saved": saved,
            "files": {k: Path(v).name for k, v in saved.items()},
            "metrics": metrics,
        }

    @ui.get("/local/job/{job_id}/file/{kind}")
    def get_local_artifact_file(job_id: str, kind: str):
        kind_map = {
            "report": "report.pdf",
            "curves": "curves.png",
            "confusion": "confusion.png",
            "model": "model.pt",
            "package": "package.zip",
            "metrics": "metrics.json",
        }
        if kind not in kind_map:
            raise HTTPException(status_code=404, detail="Unknown artifact kind")
        out_dir = st.results_root / job_id
        target = out_dir / kind_map[kind]
        if not target.is_file() and st.http:
            candidates = ["model.pt", "model.ts"] if kind == "model" else [kind]
            for sk in candidates:
                resp = st.http.get(f"/v1/jobs/{job_id}/artifacts/{sk}", headers=st.headers())
                if resp.status_code == 200:
                    out_dir.mkdir(parents=True, exist_ok=True)
                    target = out_dir / (sk if kind == "model" else kind_map[kind])
                    target.write_bytes(resp.content)
                    break
        if kind == "model" and not target.is_file() and (out_dir / "model.ts").is_file():
            target = out_dir / "model.ts"
        if not target.is_file():
            raise HTTPException(status_code=404, detail=f"{kind_map[kind]} is not available for this job")
        return FileResponse(target, filename=target.name)

    @ui.get("/local/jobs")
    def local_jobs():
        if not st.http:
            raise HTTPException(status_code=400, detail="Not paired")
        r = st.http.get("/v1/jobs", headers=st.headers())
        if r.status_code != 200:
            raise HTTPException(status_code=r.status_code, detail=r.text)
        out = []
        for j in r.json():
            cfg = j.get("config") or {}
            out.append({
                "job_id": j.get("job_id"), "state": j.get("state"),
                "job_name": j.get("job_name") or cfg.get("job_name", ""),
                "model": cfg.get("model", ""), "epochs": cfg.get("epochs", 0),
            })
        return list(reversed(out))

    @ui.post("/local/job/{job_id}/open-pdf")
    def open_pdf_report(job_id: str):
        out_dir = st.results_root / job_id
        pdf = out_dir / "report.pdf"
        if not pdf.is_file() and st.http:
            resp = st.http.get(f"/v1/jobs/{job_id}/artifacts/report", headers=st.headers())
            if resp.status_code == 200:
                out_dir.mkdir(parents=True, exist_ok=True)
                pdf.write_bytes(resp.content)
        if not pdf.is_file():
            raise HTTPException(status_code=404, detail="PDF report not found")
        if os.name == "nt":
            os.startfile(str(pdf))
        return {"ok": True, "path": str(pdf)}

    @ui.post("/local/job/{job_id}/open")
    def open_results(job_id: str):
        out_dir = st.results_root / job_id
        out_dir.mkdir(parents=True, exist_ok=True)
        opened = False
        if os.name == "nt":
            try:
                os.startfile(str(out_dir))
                opened = True
            except OSError as exc:
                raise HTTPException(status_code=500, detail=f"Could not open folder: {exc}") from exc
        return {"ok": True, "opened": opened, "path": str(out_dir)}

    @ui.post("/local/job/{job_id}/{action}")
    def job_ctrl(job_id: str, action: str):
        if not st.http or action not in ("pause", "resume", "cancel"):
            raise HTTPException(status_code=400, detail="Invalid request")
        r = st.http.post(f"/v1/jobs/{job_id}/{action}", headers=st.headers())
        return r.json()

    @ui.post("/local/match")
    async def match_query(job_id: str, file: UploadFile, tau: float = 0.80):
        if not st.http:
            raise HTTPException(status_code=400, detail="Not paired")
        raw = await file.read()
        r = st.http.post(
            "/v1/test",
            params={"job_id": job_id, "top_k": 24, "tau_high": tau, "tau_low": max(0.4, tau - 0.15)},
            files={"file": (file.filename or "query.jpg", raw, "application/octet-stream")},
            headers=st.headers(),
        )
        if r.status_code != 200:
            raise HTTPException(status_code=r.status_code, detail=r.json().get("detail", r.text))
        return r.json()

    @ui.get("/local/thumb")
    def local_thumb(rel: str):
        if not st.folder:
            raise HTTPException(status_code=404, detail="No folder")
        target = (st.folder / rel).resolve()
        if not str(target).startswith(str(st.folder.resolve())) or not target.is_file():
            raise HTTPException(status_code=404, detail="Image not found")
        return FileResponse(target)

    @ui.post("/local/benchmark")
    def benchmark(dataset_id: str):
        if not st.http:
            raise HTTPException(status_code=400, detail="Not paired")
        r = st.http.post("/v1/experiments", json={"dataset_id": dataset_id, "epochs": 2, "batch_size": 16},
                         headers=st.headers(), timeout=120.0)
        if r.status_code != 200:
            raise HTTPException(status_code=r.status_code, detail=r.json().get("detail", r.text))
        return r.json()

    @ui.post("/local/compress")
    async def compress_offload(file: UploadFile, mode: str = "auto"):
        if not st.http:
            raise HTTPException(status_code=400, detail="Not paired")
        import hashlib
        raw = await file.read()
        fname = Path(file.filename or "upload.bin").name
        r = st.http.post(
            "/v1/compress/run",
            params={"mode": mode},
            files={"file": (fname, raw, "application/octet-stream")},
            headers=st.headers(),
            timeout=600.0,
        )
        if r.status_code != 200:
            raise HTTPException(status_code=r.status_code, detail=r.text)
        meta = r.json()
        task_id = meta["task_id"]
        dl = st.http.get(f"/v1/compress/{task_id}/download", headers=st.headers(), timeout=600.0)
        if dl.status_code != 200:
            raise HTTPException(status_code=dl.status_code, detail="Failed to download compressed file")
        comp_dir = st.results_root / "compressed"
        comp_dir.mkdir(parents=True, exist_ok=True)
        out_name = Path(meta["out_name"]).name
        out_path = comp_dir / out_name
        out_path.write_bytes(dl.content)
        local_sha = hashlib.sha256(dl.content).hexdigest()
        return {
            **meta,
            "local_path": str(out_path),
            "sha256_verified": local_sha == meta.get("sha256"),
        }

    @ui.get("/local/compress/download/{filename}")
    def compress_local_download(filename: str):
        comp_dir = (st.results_root / "compressed").resolve()
        target = (comp_dir / Path(filename).name).resolve()
        if not str(target).startswith(str(comp_dir)) or not target.is_file():
            raise HTTPException(status_code=404, detail="Compressed file not found")
        return FileResponse(target, filename=target.name)

    @ui.post("/local/compress/open")
    def open_compressed_folder():
        comp_dir = st.results_root / "compressed"
        comp_dir.mkdir(parents=True, exist_ok=True)
        if os.name == "nt":
            os.startfile(str(comp_dir))
        return {"ok": True}

    return ui


def main() -> int:
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w")
    ap = argparse.ArgumentParser()
    ap.add_argument("--ui-port", type=int, default=8445)
    ap.add_argument("--no-browser", action="store_true")
    args = ap.parse_args()

    ui_app = create_client_ui_app()
    if not args.no_browser:
        threading.Timer(0.8, lambda: open_app_window(f"http://127.0.0.1:{args.ui_port}")).start()
    uvicorn.run(ui_app, host="127.0.0.1", port=args.ui_port, log_level="warning", log_config=None)
    return 0


if __name__ == "__main__":
    sys.exit(main())
