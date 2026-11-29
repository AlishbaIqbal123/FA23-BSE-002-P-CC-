"""GPUshare Server (HTML/CSS/JS UI on 127.0.0.1:8444 + HTTPS/WSS API on :8443).

    python server/web_app.py [--port 8443] [--ui-port 8444] [--no-browser]
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles

from shared import constants as C
from shared.discovery import DiscoveryResponder
from shared.netinfo import active_link_summary, ip_for_peer, primary_lan_ip
from shared.schemas import ServerAnnouncement
from shared.security import ensure_self_signed_cert, new_pairing_code, spki_sha256
from shared.web_launcher import open_app_window, web_dir
from server.job_manager import probe_gpu
from server.runtime import build_server_app
from server.trainer.telemetry import sample_gpu_stats


class ServerHost:
    def __init__(self, data_dir: Path, api_port: int = C.API_PORT) -> None:
        self.data_dir = data_dir
        self.api_port = api_port
        self.host = socket.gethostname()
        self.ip = primary_lan_ip()
        self.cert_path, self.key_path = ensure_self_signed_cert(
            data_dir / "tls", self.host, [self.ip, "127.0.0.1"]
        )
        self.fp = spki_sha256(self.cert_path)
        self.pairing_code = new_pairing_code()
        self.logs: list[str] = []
        self._api_app = None
        self._uvicorn: uvicorn.Server | None = None
        self._api_thread: threading.Thread | None = None
        self._responder: DiscoveryResponder | None = None
        self.running = False

    def log(self, msg: str) -> None:
        self.logs.append(f"[{time.strftime('%H:%M:%S')}] {msg}")
        self.logs = self.logs[-120:]

    def start(self) -> None:
        if self.running:
            return
        self.ip = primary_lan_ip()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.cert_path, self.key_path = ensure_self_signed_cert(
            self.data_dir / "tls", self.host, [self.ip, "127.0.0.1"]
        )
        self.fp = spki_sha256(self.cert_path)
        self._api_app = build_server_app(
            data_dir=self.data_dir,
            pairing_code=self.pairing_code,
            server_id=self.fp[:16],
            spki_sha256=self.fp,
            start_dispatcher=True,
        )
        self._api_app.state.on_event = self.log
        cfg = uvicorn.Config(
            self._api_app, host="0.0.0.0", port=self.api_port,
            ssl_certfile=str(self.cert_path), ssl_keyfile=str(self.key_path),
            log_level="warning", log_config=None,
        )
        srv = uvicorn.Server(cfg)
        self._uvicorn = srv

        def _run() -> None:
            try:
                srv.run()
            except SystemExit as exc:
                self.running = False
                if self._responder:
                    self._responder.stop()
                    self._responder = None
                self.log(f"ERROR: Port {self.api_port} is busy or still closing (exit {exc.code}); wait 2s and click Start Server.")
            except BaseException as exc:  # noqa: BLE001
                self.running = False
                if self._responder:
                    self._responder.stop()
                    self._responder = None
                self.log(f"ERROR: {exc}")

        self._api_thread = threading.Thread(target=_run, daemon=True)
        self._api_thread.start()
        caps = probe_gpu()
        self._responder = DiscoveryResponder(
            lambda peer: (
                self.log(f"Discovery ping answered for {peer}"),
                ServerAnnouncement(
                    server_id=self.fp[:16], hostname=self.host, ip=ip_for_peer(peer),
                    api_port=self.api_port, spki_sha256=self.fp, gpu_name=caps["gpu_name"],
                    vram_mb=caps["vram_total_mb"], cuda=caps["cuda"],
                ),
            )[1]
        )
        self._responder.start()
        self.running = True
        self.log(f"Listening on https://0.0.0.0:{self.api_port} (LAN IP: {self.ip}) | Code: {self.pairing_code}")

    def stop(self) -> None:
        if self._responder:
            self._responder.stop()
            self._responder = None
        if self._uvicorn:
            self._uvicorn.should_exit = True
            self._uvicorn = None
        if self._api_thread and self._api_thread.is_alive():
            self._api_thread.join(timeout=3.0)
        self._api_thread = None
        self.running = False
        self.log("Server stopped.")


def create_server_ui_app(host_ctrl: ServerHost) -> FastAPI:
    ui = FastAPI(title="GPUshare Server UI")
    wdir = web_dir()
    ui.mount("/static", StaticFiles(directory=str(wdir)), name="static")

    @ui.get("/")
    def index():
        return FileResponse(wdir / "server.html")

    @ui.get("/local/status")
    def status():
        caps = probe_gpu()
        stats = sample_gpu_stats()
        jobs = host_ctrl._api_app.state.db.list_jobs() if host_ctrl._api_app else []
        parsed_jobs = []
        active_job = None
        active_epochs = []
        active_log = ""
        active_telemetry = None
        for j in jobs:
            cfg = json.loads(j["config_json"])
            row = {**j, "model": cfg.get("model", ""), "epochs_total": cfg.get("epochs", 0)}
            parsed_jobs.append(row)
            if j["state"] in ("training", "testing", "packaging"):
                active_job = row
        # For Live Monitor, show the active job or fall back to the most recent job
        monitor_job = active_job or (parsed_jobs[-1] if parsed_jobs else None)
        if monitor_job:
            active_epochs = host_ctrl._api_app.state.db.get_epochs(monitor_job["job_id"])
            jdir = host_ctrl._api_app.state.store.job_dir(monitor_job["job_id"])
            lp = jdir / "logs" / "train.log"
            if lp.exists():
                active_log = lp.read_text(encoding="utf-8")[-4000:]
            tp = jdir / "telemetry.json"
            if tp.exists():
                try:
                    active_telemetry = json.loads(tp.read_text(encoding="utf-8"))
                except Exception:  # noqa: BLE001
                    pass
        upload_state = host_ctrl._api_app.state.upload_state if host_ctrl._api_app else {}
        from .compress import has_ffmpeg
        comp_tasks = [
            {k: v for k, v in t.items() if k != "out_path"}
            for t in (getattr(host_ctrl._api_app.state, "compress_tasks", []) if host_ctrl._api_app else [])
        ]
        return {
            "running": host_ctrl.running,
            "ip": host_ctrl.ip,
            "port": host_ctrl.api_port,
            "discovery_port": C.DISCOVERY_PORT,
            "pairing_code": host_ctrl.pairing_code,
            "spki": host_ctrl.fp,
            "gpu": caps,
            "stats": stats,
            "logs": host_ctrl.logs,
            "jobs": parsed_jobs,
            "queue_count": sum(1 for j in parsed_jobs if j["state"] == "queued"),
            "active_count": sum(1 for j in parsed_jobs if j["state"] in ("training", "testing", "packaging")),
            "completed_count": sum(1 for j in parsed_jobs if j["state"] == "completed"),
            "upload_state": upload_state,
            "active_job": monitor_job,
            "active_telemetry": active_telemetry,
            "active_epochs": active_epochs,
            "active_log": active_log,
            "ffmpeg_available": has_ffmpeg(),
            "compress_tasks": comp_tasks,
        }

    @ui.post("/local/toggle")
    def toggle():
        if host_ctrl.running:
            host_ctrl.stop()
        else:
            host_ctrl.start()
        return {"running": host_ctrl.running}

    @ui.post("/local/jobs/{job_id}/{action}")
    def job_action(job_id: str, action: str):
        if not host_ctrl._api_app or action not in ("pause", "resume", "cancel"):
            raise HTTPException(status_code=400, detail="Invalid action")
        return getattr(host_ctrl._api_app.state.job_mgr, action)(job_id)

    @ui.post("/local/open-data")
    def open_data():
        if os.name == "nt":
            os.startfile(str(host_ctrl.data_dir))
        return {"ok": True}

    @ui.post("/local/open-compress")
    def open_compress():
        cdir = host_ctrl.data_dir / "compress"
        cdir.mkdir(parents=True, exist_ok=True)
        if os.name == "nt":
            os.startfile(str(cdir))
        return {"ok": True}

    return ui


def main() -> int:
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w")
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=C.API_PORT)
    ap.add_argument("--ui-port", type=int, default=8444)
    ap.add_argument("--no-browser", action="store_true")
    ap.add_argument("--data", type=Path, default=(Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else ROOT / "server") / "data")
    args = ap.parse_args()

    ctrl = ServerHost(data_dir=args.data, api_port=args.port)
    ctrl.start()
    ui_app = create_server_ui_app(ctrl)
    if not args.no_browser:
        threading.Timer(0.8, lambda: open_app_window(f"http://127.0.0.1:{args.ui_port}")).start()
    uvicorn.run(ui_app, host="127.0.0.1", port=args.ui_port, log_level="warning", log_config=None)
    return 0


if __name__ == "__main__":
    sys.exit(main())
