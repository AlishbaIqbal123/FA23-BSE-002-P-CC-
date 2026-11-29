"""LANShare standalone Web UI app (127.0.0.1:8446) + TCP/UDP transfer engine."""

from __future__ import annotations

import argparse
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import uvicorn
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from lanshare.engine import LanShareReceiver, read_history, send_path
from lanshare.protocol import LANSHARE_TCP_PORT, LANSHARE_UDP_PORT, discover_peers
from shared.netinfo import primary_lan_ip
from shared.web_launcher import open_app_window, web_dir


class SendBody(BaseModel):
    target_ip: str
    port: int = LANSHARE_TCP_PORT
    path: str
    compress: bool = False


class PathBody(BaseModel):
    path: str


def _pick_dialog(folder: bool) -> str:
    if os.name != "nt":
        return ""
    if folder:
        ps = (
            "Add-Type -AssemblyName System.Windows.Forms; "
            "$d = New-Object System.Windows.Forms.FolderBrowserDialog; "
            "if ($d.ShowDialog() -eq 'OK') { $d.SelectedPath }"
        )
    else:
        ps = (
            "Add-Type -AssemblyName System.Windows.Forms; "
            "$d = New-Object System.Windows.Forms.OpenFileDialog; "
            "if ($d.ShowDialog() -eq 'OK') { $d.FileName }"
        )
    proc = subprocess.run(["powershell", "-NoProfile", "-STA", "-Command", ps], capture_output=True, text=True)
    return (proc.stdout or "").strip()


def create_lanshare_ui_app(
    base_dir: Path | None = None,
    auto_start_rx: bool | None = True,
    role: str = "both",
) -> FastAPI:
    role = role if role in ("both", "server", "client") else "both"
    if auto_start_rx is None:
        auto_start_rx = role in ("both", "server")
    base = base_dir or (Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else ROOT)
    save_dir = base / "LANShare_Received"
    history_file = base / "lanshare_history.json"

    rx = LanShareReceiver(save_dir=save_dir, history_file=history_file)
    if auto_start_rx:
        try:
            rx.start()
        except OSError:
            pass

    tx_state: dict[str, Any] = {"active": False, "sent_bytes": 0, "total_bytes": 0, "mbps": 0.0, "file": "", "done_msg": "", "ok": True}
    ip_cache: dict[str, Any] = {"ip": "127.0.0.1", "ts": 0.0}

    def _refresh_ip() -> None:
        try:
            ip_cache["ip"] = primary_lan_ip()
            ip_cache["ts"] = time.monotonic()
        except Exception:
            pass

    threading.Thread(target=_refresh_ip, daemon=True).start()

    app = FastAPI(title="LANShare UI")
    wdir = web_dir()
    app.mount("/static", StaticFiles(directory=str(wdir)), name="static")
    app.state.rx = rx

    @app.get("/")
    def index():
        return FileResponse(wdir / "lanshare.html")

    @app.get("/local/lanshare/discover")
    def discover():
        return discover_peers(timeout=2.0, port=LANSHARE_UDP_PORT)

    @app.post("/local/lanshare/pick-file")
    def pick_file():
        return {"path": _pick_dialog(folder=False)}

    @app.post("/local/lanshare/pick-folder")
    def pick_folder():
        return {"path": _pick_dialog(folder=True)}

    @app.post("/local/lanshare/save-dir")
    def set_save_dir(body: PathBody):
        p = Path(body.path)
        p.mkdir(parents=True, exist_ok=True)
        rx.save_dir = p
        return {"save_dir": str(p)}

    @app.post("/local/lanshare/open-save")
    def open_save():
        rx.save_dir.mkdir(parents=True, exist_ok=True)
        if os.name == "nt":
            os.startfile(str(rx.save_dir))
        return {"ok": True}

    @app.post("/local/lanshare/receiver/toggle")
    def toggle_rx():
        if rx.running:
            rx.stop()
        else:
            rx.start()
        return {"running": rx.running}

    @app.post("/local/lanshare/send")
    def start_send(body: SendBody):
        src = Path(body.path)
        if not src.exists():
            raise HTTPException(status_code=400, detail=f"Path not found: {body.path}")
        if tx_state["active"]:
            raise HTTPException(status_code=409, detail="Transfer already in progress")

        tx_state.update({"active": True, "sent_bytes": 0, "total_bytes": 1, "mbps": 0.0, "file": src.name, "done_msg": "", "ok": True})

        def _worker() -> None:
            try:
                def _prog(sent: int, total: int, mbps: float, rel: str) -> None:
                    tx_state.update({"sent_bytes": sent, "total_bytes": total, "mbps": round(mbps, 2), "file": rel})

                res = send_path(body.target_ip, src, history_file, port=body.port, compress=body.compress, progress_cb=_prog)
                tx_state.update({
                    "active": False, "ok": True,
                    "done_msg": f"Sent {res['item']} ({res['files']} files, {res['total_bytes']/(1024*1024):.2f} MB) @ {res['mbps']} MB/s in {res['elapsed_s']}s",
                })
            except Exception as exc:  # noqa: BLE001
                tx_state.update({"active": False, "ok": False, "done_msg": f"ERROR: {exc}"})

        threading.Thread(target=_worker, daemon=True).start()
        return {"started": True}

    @app.get("/local/lanshare/status")
    def status():
        if time.monotonic() - ip_cache["ts"] > 30.0:
            ip_cache["ts"] = time.monotonic()
            threading.Thread(target=_refresh_ip, daemon=True).start()
        return {
            "role": role,
            "ip": ip_cache["ip"],
            "tcp_port": rx.tcp_port,
            "udp_port": rx.udp_port,
            "save_dir": str(rx.save_dir),
            "receiver_running": rx.running,
            "rx_progress": rx.progress,
            "tx_progress": tx_state,
            "history": read_history(history_file),
        }

    return app


def main() -> int:
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w")
    ap = argparse.ArgumentParser()
    ap.add_argument("--role", choices=["both", "server", "client"], default="both")
    ap.add_argument("--ui-port", type=int, default=0)
    ap.add_argument("--no-browser", action="store_true")
    args = ap.parse_args()

    ui_port = args.ui_port or (8447 if args.role == "client" else 8446)
    app = create_lanshare_ui_app(auto_start_rx=(args.role != "client"), role=args.role)
    if not args.no_browser:
        threading.Timer(0.8, lambda: open_app_window(f"http://127.0.0.1:{ui_port}")).start()
    uvicorn.run(app, host="127.0.0.1", port=ui_port, log_level="warning", log_config=None)
    return 0


if __name__ == "__main__":
    sys.exit(main())
