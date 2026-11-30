"""LANShare standalone Web UI app (127.0.0.1:8446) + TCP/UDP transfer engine."""

from __future__ import annotations

import argparse
import ctypes
import ctypes.wintypes
import json
import os
import socket
import subprocess
import sys
import tempfile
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
from shared.netinfo import network_modes_status, same_subnet, valid_ipv4
from shared.web_launcher import open_app_window, web_dir
from tools.netsetup import is_admin, run_netsetup_action


class SendBody(BaseModel):
    target_ip: str
    port: int = LANSHARE_TCP_PORT
    path: str
    compress: bool = False
    mode: str = "lan"


class ModeBody(BaseModel):
    mode: str


class RoleBody(BaseModel):
    role: str


class NetSetupBody(BaseModel):
    action: str
    role: str = "client"
    adapter: str = ""
    ip: str = ""
    prefix: int = 24
    peer: str = ""
    dry_run: bool = False
    force: bool = False


class TestPeerBody(BaseModel):
    target_ip: str
    port: int = LANSHARE_TCP_PORT
    mode: str = "lan"


class PathBody(BaseModel):
    path: str


def _run_elevated_netsetup(payload: dict[str, Any]) -> dict[str, Any]:
    """Run netsetup action via Windows UAC elevation using this same executable."""
    if os.name != "nt":
        return {"ok": False, "exit_code": 1, "log": "Elevation helper is Windows-only.", "is_admin": False}

    fd_in, in_path = tempfile.mkstemp(prefix="lanshare_ns_in_", suffix=".json")
    fd_out, out_path = tempfile.mkstemp(prefix="lanshare_ns_out_", suffix=".json")
    os.close(fd_in)
    os.close(fd_out)
    Path(in_path).write_text(json.dumps(payload), encoding="utf-8")

    try:
        if getattr(sys, "frozen", False):
            exe = sys.executable
            params = f'--netsetup-exec "{in_path}" --netsetup-out "{out_path}"'
        else:
            exe = sys.executable
            script = str(Path(__file__).resolve())
            params = f'"{script}" --netsetup-exec "{in_path}" --netsetup-out "{out_path}"'

        class SHELLEXECUTEINFOW(ctypes.Structure):
            _fields_ = [
                ("cbSize", ctypes.wintypes.DWORD),
                ("fMask", ctypes.wintypes.ULONG),
                ("hwnd", ctypes.wintypes.HWND),
                ("lpVerb", ctypes.wintypes.LPCWSTR),
                ("lpFile", ctypes.wintypes.LPCWSTR),
                ("lpParameters", ctypes.wintypes.LPCWSTR),
                ("lpDirectory", ctypes.wintypes.LPCWSTR),
                ("nShow", ctypes.c_int),
                ("hInstApp", ctypes.wintypes.HINSTANCE),
                ("lpIDList", ctypes.c_void_p),
                ("lpClass", ctypes.wintypes.LPCWSTR),
                ("hkeyClass", ctypes.wintypes.HKEY),
                ("dwHotKey", ctypes.wintypes.DWORD),
                ("hIcon", ctypes.wintypes.HANDLE),
                ("hProcess", ctypes.wintypes.HANDLE),
            ]

        SEE_MASK_NOCLOSEPROCESS = 0x00000040
        sei = SHELLEXECUTEINFOW()
        sei.cbSize = ctypes.sizeof(SHELLEXECUTEINFOW)
        sei.fMask = SEE_MASK_NOCLOSEPROCESS
        sei.lpVerb = "runas"
        sei.lpFile = exe
        sei.lpParameters = params
        sei.lpDirectory = str(Path(exe).parent)
        sei.nShow = 0  # SW_HIDE

        if not ctypes.windll.shell32.ShellExecuteExW(ctypes.byref(sei)):
            err = ctypes.GetLastError()
            cancelled = err == 1223  # ERROR_CANCELLED
            return {
                "ok": False,
                "cancelled": cancelled,
                "exit_code": 1,
                "log": (
                    "Administrator UAC prompt was cancelled. Accept the Windows prompt to apply network changes."
                    if cancelled else f"Failed to elevate (Win32 error {err})."
                ),
                "is_admin": False,
            }

        if sei.hProcess:
            ctypes.windll.kernel32.WaitForSingleObject(sei.hProcess, 45000)
            ctypes.windll.kernel32.CloseHandle(sei.hProcess)

        out_file = Path(out_path)
        if out_file.exists() and out_file.stat().st_size > 0:
            data = json.loads(out_file.read_text(encoding="utf-8"))
            data["elevated"] = True
            return data
        return {"ok": False, "exit_code": 1, "log": "Elevated setup completed without output.", "is_admin": False}
    finally:
        Path(in_path).unlink(missing_ok=True)
        Path(out_path).unlink(missing_ok=True)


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

    role_state = {"role": role}
    tx_state: dict[str, Any] = {
        "active": False,
        "stage": "idle",
        "sent_bytes": 0,
        "total_bytes": 0,
        "remaining_bytes": 0,
        "percent": 0.0,
        "mbps": 0.0,
        "eta_s": 0,
        "files_done": 0,
        "total_files": 0,
        "file": "",
        "mode": "lan",
        "synced": False,
        "done_msg": "",
        "ok": True,
    }
    net_cache: dict[str, Any] = {
        "net": network_modes_status(adapters=[]),
        "ts": 0.0,
        "selected_mode": "lan",
        "user_picked": False,
        "refreshing": False,
        "ready": False,
    }

    def _compute_alert(mode: str, net: dict[str, Any]) -> dict[str, str]:
        if not net_cache["ready"]:
            return {"level": "info", "title": "Checking Network", "message": "", "action_mode": ""}
        lan = net["lan"]
        wifi = net["wifi"]
        if mode == "lan":
            if lan["available"]:
                return {"level": "ok", "title": "Direct LAN Ready", "message": "", "action_mode": ""}
            if wifi["available"]:
                return {
                    "level": "warn",
                    "title": "LAN Cable Not Connected",
                    "message": lan["issue"],
                    "action_mode": "wifi",
                }
            return {
                "level": "err",
                "title": "No Network / IP Connected",
                "message": f"{lan['issue']} {wifi['issue']}",
                "action_mode": "",
            }
        # mode == "wifi"
        if wifi["available"]:
            return {"level": "ok", "title": "Same Wi-Fi Ready", "message": "", "action_mode": ""}
        if lan["available"]:
            return {
                "level": "warn",
                "title": "Wi-Fi Not Connected",
                "message": wifi["issue"],
                "action_mode": "lan",
            }
        return {
            "level": "err",
            "title": "No Network / IP Connected",
            "message": f"{wifi['issue']} {lan['issue']}",
            "action_mode": "",
        }

    def _refresh_net(force: bool = False) -> None:
        if net_cache["refreshing"] and not force:
            return
        net_cache["refreshing"] = True
        try:
            if force:
                from shared.netinfo import list_adapters
                net = network_modes_status(list_adapters(use_cache=False))
            else:
                net = network_modes_status()
            net_cache["net"] = net
            net_cache["ts"] = time.monotonic()
            net_cache["ready"] = True
            if not net_cache["user_picked"] and net["recommended_mode"] in ("lan", "wifi"):
                net_cache["selected_mode"] = net["recommended_mode"]
        except Exception:
            pass
        finally:
            net_cache["refreshing"] = False

    threading.Thread(target=_refresh_net, daemon=True).start()

    app = FastAPI(title="LANShare UI")
    wdir = web_dir()
    app.mount("/static", StaticFiles(directory=str(wdir)), name="static")
    app.state.rx = rx

    @app.get("/")
    def index():
        return FileResponse(wdir / "lanshare.html")

    @app.get("/local/lanshare/discover")
    def discover(mode: str = "all"):
        mode_norm = mode if mode in ("lan", "wifi", "all") else "all"
        _refresh_net(force=False)
        net = net_cache["net"]
        peers = discover_peers(timeout=2.0, port=LANSHARE_UDP_PORT, mode=mode_norm)
        warning = ""
        if mode_norm in ("lan", "wifi") and not net[mode_norm]["available"]:
            warning = net[mode_norm]["issue"]
        return {"mode": mode_norm, "peers": peers, "network": net, "warning": warning}

    @app.post("/local/lanshare/mode")
    def set_mode(body: ModeBody):
        if body.mode not in ("lan", "wifi"):
            raise HTTPException(status_code=400, detail="Mode must be 'lan' or 'wifi'")
        net_cache["selected_mode"] = body.mode
        net_cache["user_picked"] = True
        _refresh_net(force=False)
        net = net_cache["net"]
        return {
            "selected_mode": body.mode,
            "network": net,
            "network_alert": _compute_alert(body.mode, net),
        }

    @app.post("/local/lanshare/network/refresh")
    def refresh_network():
        _refresh_net(force=True)
        mode = net_cache["selected_mode"]
        net = net_cache["net"]
        return {
            "selected_mode": mode,
            "network": net,
            "network_alert": _compute_alert(mode, net),
        }

    @app.post("/local/lanshare/test-peer")
    def test_peer(body: TestPeerBody):
        ip = body.target_ip.strip()
        mode = body.mode if body.mode in ("lan", "wifi") else "lan"
        if not ip or not valid_ipv4(ip):
            return {
                "ok": False,
                "level": "err",
                "message": "Receiver IP is missing or invalid. Enter a valid IPv4 address (e.g. 192.168.50.1).",
                "latency_ms": None,
            }
        _refresh_net(force=False)
        net = net_cache["net"]
        m_info = net[mode]
        if not ip.startswith("127.") and not m_info["available"]:
            return {
                "ok": False,
                "level": "warn",
                "message": m_info["issue"],
                "latency_ms": None,
            }
        t0 = time.perf_counter()
        try:
            with socket.create_connection((ip, body.port), timeout=2.0):
                ms = round((time.perf_counter() - t0) * 1000.0, 1)
            return {
                "ok": True,
                "level": "ok",
                "message": f"Connected to {ip}:{body.port} in {ms} ms via {'Direct LAN' if mode == 'lan' else 'Same Wi-Fi'}. Ready to transfer!",
                "latency_ms": ms,
            }
        except ConnectionRefusedError:
            return {
                "ok": False,
                "level": "warn",
                "message": f"{ip} is reachable, but Receiver Mode is not started on port {body.port}. Click 'Start Receiver' on the target PC.",
                "latency_ms": None,
            }
        except OSError as exc:
            extra = ""
            if not ip.startswith("127.") and m_info["ip"] and not same_subnet(m_info["ip"], ip, m_info["prefix"]):
                extra = f" Your {mode.upper()} IP ({m_info['ip']}/{m_info['prefix']}) is on a different subnet from {ip}."
            return {
                "ok": False,
                "level": "err",
                "message": f"Cannot reach {ip}:{body.port} ({exc}).{extra}",
                "latency_ms": None,
            }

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
            try:
                rx.start()
            except OSError as exc:
                raise HTTPException(
                    status_code=409,
                    detail=f"Could not start Receiver on TCP:{rx.tcp_port} / UDP:{rx.udp_port} ({exc})",
                ) from exc
        return {"running": rx.running}

    @app.post("/local/lanshare/send")
    def start_send(body: SendBody):
        target_ip = body.target_ip.strip()
        mode = body.mode if body.mode in ("lan", "wifi") else net_cache["selected_mode"]
        if not target_ip:
            raise HTTPException(status_code=400, detail="Receiver IP is missing. Scan for peers or enter a valid IPv4 address.")
        if not valid_ipv4(target_ip):
            raise HTTPException(status_code=400, detail=f"Invalid Receiver IPv4 address: {target_ip!r}")

        src = Path(body.path.strip())
        if not body.path.strip() or not src.exists():
            raise HTTPException(status_code=400, detail=f"File or folder not found: {body.path}")

        _refresh_net(force=False)
        net = net_cache["net"]
        if not target_ip.startswith("127.") and not net[mode]["available"]:
            raise HTTPException(status_code=400, detail=net[mode]["issue"])

        if tx_state["active"]:
            raise HTTPException(status_code=409, detail="Transfer already in progress")

        tx_state.update({
            "active": True,
            "stage": "connecting",
            "sent_bytes": 0,
            "total_bytes": 1,
            "remaining_bytes": 1,
            "percent": 0.0,
            "mbps": 0.0,
            "eta_s": 0,
            "files_done": 0,
            "total_files": 0,
            "file": src.name,
            "mode": mode,
            "synced": False,
            "done_msg": "",
            "ok": True,
        })

        def _worker() -> None:
            try:
                def _detail(info: dict[str, Any]) -> None:
                    tx_state.update({
                        "stage": info.get("stage", "transferring"),
                        "sent_bytes": info.get("sent_bytes", 0),
                        "total_bytes": info.get("total_bytes", 1),
                        "remaining_bytes": info.get("remaining_bytes", 0),
                        "percent": info.get("percent", 0.0),
                        "mbps": info.get("mbps", 0.0),
                        "eta_s": info.get("eta_s", 0),
                        "files_done": info.get("files_done", 0),
                        "total_files": info.get("total_files", 0),
                        "file": info.get("file", src.name),
                        "synced": bool(info.get("synced", False)),
                    })

                res = send_path(
                    target_ip,
                    src,
                    history_file,
                    port=body.port,
                    compress=body.compress,
                    mode=mode,
                    progress_detail_cb=_detail,
                )
                tx_state.update({
                    "active": False,
                    "stage": "complete",
                    "percent": 100.0,
                    "remaining_bytes": 0,
                    "eta_s": 0,
                    "ok": True,
                    "synced": True,
                    "done_msg": (
                        f"Sent {res['item']} ({res['files']} files, "
                        f"{res['total_bytes']/(1024*1024):.2f} MB) @ {res['mbps']} MB/s in {res['elapsed_s']}s"
                    ),
                })
            except Exception as exc:  # noqa: BLE001
                tx_state.update({
                    "active": False,
                    "stage": "error",
                    "ok": False,
                    "done_msg": f"ERROR: {exc}",
                })

        threading.Thread(target=_worker, daemon=True).start()
        return {"started": True, "mode": mode}

    @app.post("/local/lanshare/role")
    def set_role(body: RoleBody):
        if body.role not in ("both", "server", "client"):
            raise HTTPException(status_code=400, detail="Role must be 'both', 'server', or 'client'")
        role_state["role"] = body.role
        if body.role in ("both", "server") and not rx.running:
            try:
                rx.start()
            except OSError:
                pass
        return {"role": role_state["role"], "receiver_running": rx.running}

    @app.post("/local/lanshare/netsetup")
    def netsetup_endpoint(body: NetSetupBody):
        allowed = ("analyze", "set", "firewall", "revert", "test", "wizard")
        if body.action not in allowed:
            raise HTTPException(status_code=400, detail=f"Invalid netsetup action: {body.action}")
        needs_admin = body.action in ("set", "firewall", "revert", "wizard") and not body.dry_run
        if needs_admin and os.name == "nt" and not is_admin():
            res = _run_elevated_netsetup(body.model_dump())
        else:
            res = run_netsetup_action(
                action=body.action,
                role=body.role,
                adapter=body.adapter,
                ip=body.ip,
                prefix=body.prefix,
                peer=body.peer,
                dry_run=body.dry_run,
                force=body.force,
            )
        _refresh_net(force=True)
        net = net_cache["net"]
        mode = net_cache["selected_mode"]
        return {
            **res,
            "selected_mode": mode,
            "network": net,
            "network_alert": _compute_alert(mode, net),
        }

    @app.get("/local/lanshare/status")
    def status():
        if time.monotonic() - net_cache["ts"] > 8.0 and not net_cache["refreshing"]:
            threading.Thread(target=_refresh_net, daemon=True).start()
        net = net_cache["net"]
        mode = net_cache["selected_mode"]
        mode_ip = net[mode]["ip"] if net[mode]["ip"] else ""
        fallback_ip = net["lan"]["ip"] or net["wifi"]["ip"] or ""
        display_ip = mode_ip or fallback_ip or "127.0.0.1"
        ip_missing = not net[mode]["available"]
        return {
            "role": role_state["role"],
            "is_admin": is_admin(),
            "ip": display_ip,
            "mode_ip": mode_ip,
            "ip_missing": ip_missing,
            "selected_mode": mode,
            "network": net,
            "network_alert": _compute_alert(mode, net),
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
    ap.add_argument("--netsetup-exec", default="")
    ap.add_argument("--netsetup-out", default="")
    args = ap.parse_args()

    if args.netsetup_exec:
        payload = json.loads(Path(args.netsetup_exec).read_text(encoding="utf-8"))
        res = run_netsetup_action(
            action=payload.get("action", "analyze"),
            role=payload.get("role", "client"),
            adapter=payload.get("adapter", ""),
            ip=payload.get("ip", ""),
            prefix=int(payload.get("prefix", 24)),
            peer=payload.get("peer", ""),
            dry_run=bool(payload.get("dry_run", False)),
            force=bool(payload.get("force", False)),
        )
        if args.netsetup_out:
            Path(args.netsetup_out).write_text(json.dumps(res), encoding="utf-8")
        return 0 if res.get("ok") else 1

    ui_port = args.ui_port or (8447 if args.role == "client" else 8446)
    app = create_lanshare_ui_app(auto_start_rx=(args.role != "client"), role=args.role)
    if not args.no_browser:
        threading.Timer(0.8, lambda: open_app_window(f"http://127.0.0.1:{ui_port}")).start()
    uvicorn.run(app, host="127.0.0.1", port=ui_port, log_level="warning", log_config=None)
    return 0


if __name__ == "__main__":
    sys.exit(main())
