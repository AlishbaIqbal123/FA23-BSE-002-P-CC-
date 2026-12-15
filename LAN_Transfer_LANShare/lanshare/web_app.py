"""LANShare standalone Web UI app (127.0.0.1:8446) + TCP/UDP transfer engine."""

from __future__ import annotations

import argparse
import ctypes
import ctypes.wintypes
import hashlib
import json
import os
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import zlib
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import uvicorn
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from lanshare.engine import (
    LanShareReceiver, append_message, delete_message, edit_message,
    read_history, send_chat_control, send_chat_message, send_path_multi,
)
from lanshare.protocol import FT_PING, LANSHARE_TCP_PORT, LANSHARE_UDP_PORT, discover_peers, send_frame
from shared.netinfo import network_modes_status, same_subnet, valid_ipv4
from shared.web_launcher import open_app_window, web_dir
from tools.netsetup import firewall_rules_present, is_admin, run_netsetup_action


def ui_asset_hash(wdir: Path | None = None) -> str:
    """Return deterministic hash of bundled UI HTML/CSS to bust stale browser caches on upgrade."""
    d = wdir or web_dir()
    h = hashlib.sha256()
    for name in ("lanshare.html", "lanshare.css"):
        p = d / name
        if p.exists():
            h.update(p.read_bytes())
    return h.hexdigest()[:10]


class SendBody(BaseModel):
    target_ip: str = ""
    target_ips: list[str] = []
    targets: list[dict[str, Any]] = []
    port: int = LANSHARE_TCP_PORT
    path: str
    compress: bool = False
    mode: str = "lan"


class ChatSendBody(BaseModel):
    target_ip: str = ""
    target_ips: list[str] = []
    targets: list[dict[str, Any]] = []
    port: int = LANSHARE_TCP_PORT
    text: str = ""
    voice_b64: str = ""
    voice_mime: str = "audio/webm"
    voice_sec: float = 0.0
    reply_to: dict[str, Any] | None = None
    mode: str = "wifi"


class ChatEditBody(BaseModel):
    id: str
    text: str
    targets: list[dict[str, Any]] = []


class ChatDeleteBody(BaseModel):
    id: str
    for_everyone: bool = False
    targets: list[dict[str, Any]] = []


class PeerStateBody(BaseModel):
    ip: str
    archived: bool | None = None
    locked: bool | None = None
    custom_name: str | None = None
    hostname: str = ""
    port: int = LANSHARE_TCP_PORT


class LockPinBody(BaseModel):
    pin: str = ""


class ModeBody(BaseModel):
    mode: str


class RoleBody(BaseModel):
    role: str


class ProfileBody(BaseModel):
    display_name: str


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
            "$f = New-Object System.Windows.Forms.Form; $f.TopMost = $true; "
            "$d = New-Object System.Windows.Forms.FolderBrowserDialog; "
            "if ($d.ShowDialog($f) -eq 'OK') { $d.SelectedPath }; "
            "$f.Dispose()"
        )
    else:
        ps = (
            "Add-Type -AssemblyName System.Windows.Forms; "
            "$f = New-Object System.Windows.Forms.Form; $f.TopMost = $true; "
            "$d = New-Object System.Windows.Forms.OpenFileDialog; "
            "if ($d.ShowDialog($f) -eq 'OK') { $d.FileName }; "
            "$f.Dispose()"
        )
    proc = subprocess.run(["powershell", "-NoProfile", "-STA", "-Command", ps], capture_output=True, text=True)
    return (proc.stdout or "").strip()


def _enum_explorer_hwnds() -> set[int]:
    if os.name != "nt":
        return set()
    user32 = ctypes.windll.user32
    hwnds: set[int] = set()
    enum_proc = ctypes.WINFUNCTYPE(ctypes.wintypes.BOOL, ctypes.wintypes.HWND, ctypes.wintypes.LPARAM)

    def _cb(hwnd, _lparam):
        if user32.IsWindowVisible(hwnd):
            cls = ctypes.create_unicode_buffer(64)
            user32.GetClassNameW(hwnd, cls, 64)
            if cls.value == "CabinetWClass":
                hwnds.add(int(hwnd))
        return True

    user32.EnumWindows(enum_proc(_cb), 0)
    return hwnds


def _bring_hwnd_front(hwnd: int) -> None:
    if os.name != "nt" or not hwnd:
        return
    user32 = ctypes.windll.user32
    SW_RESTORE = 9
    HWND_TOPMOST = -1
    HWND_NOTOPMOST = -2
    SWP_FLAGS = 0x0043  # SWP_NOSIZE | SWP_NOMOVE | SWP_SHOWWINDOW
    try:
        user32.ShowWindow(hwnd, SW_RESTORE)
        user32.SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0, SWP_FLAGS)
        user32.SetWindowPos(hwnd, HWND_NOTOPMOST, 0, 0, 0, 0, SWP_FLAGS)
        user32.SetForegroundWindow(hwnd)
    except Exception:  # noqa: BLE001
        pass


def _open_folder_windows(folder: Path) -> str:
    """Open folder in a fresh foreground Windows Explorer window and return normalized path."""
    target = folder.resolve()
    target.mkdir(parents=True, exist_ok=True)
    norm = os.path.normpath(str(target))
    if os.name != "nt":
        return norm

    before = _enum_explorer_hwnds()
    subprocess.Popen(["explorer.exe", "/n,", norm])

    def _raise_new_window() -> None:
        deadline = time.monotonic() + 1.5
        while time.monotonic() < deadline:
            time.sleep(0.1)
            after = _enum_explorer_hwnds()
            added = after - before
            if added:
                for hwnd in added:
                    _bring_hwnd_front(hwnd)
                return

    threading.Thread(target=_raise_new_window, daemon=True).start()
    return norm


def create_lanshare_ui_app(
    base_dir: Path | None = None,
    auto_start_rx: bool | None = True,
    role: str = "both",
    enable_bg_discovery: bool | None = None,
) -> FastAPI:
    role = role if role in ("both", "server", "client") else "both"
    if auto_start_rx is None:
        auto_start_rx = role in ("both", "server")
    if enable_bg_discovery is None:
        enable_bg_discovery = bool(auto_start_rx)
    base = base_dir or (Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else ROOT)
    save_dir = base / "LANShare_Received"
    if base_dir is not None:
        data_dir = base
    else:
        data_dir = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "LANShare"
        data_dir.mkdir(parents=True, exist_ok=True)
    history_file = data_dir / "lanshare_history.json"
    msg_file = data_dir / "lanshare_messages.json"
    peers_file = data_dir / "lanshare_peers.json"
    profile_file = data_dir / "lanshare_profile.json"
    legacy_profile = base / "lanshare_profile.json"

    default_name = socket.gethostname()
    saved_pin = ""
    for pf in (profile_file, legacy_profile):
        try:
            if pf.exists():
                pdata = json.loads(pf.read_text(encoding="utf-8"))
                if isinstance(pdata, dict):
                    if str(pdata.get("display_name", "")).strip():
                        default_name = str(pdata["display_name"]).strip()[:40]
                    if str(pdata.get("lock_pin", "")).strip():
                        saved_pin = str(pdata["lock_pin"]).strip()[:12]
                    break
        except Exception:  # noqa: BLE001
            pass
    profile_state = {"display_name": default_name, "lock_pin": saved_pin}

    rx = LanShareReceiver(
        save_dir=save_dir,
        history_file=history_file,
        msg_file=msg_file,
        display_name_fn=lambda: profile_state["display_name"],
    )
    if auto_start_rx:
        try:
            rx.start()
        except OSError:
            pass

    role_state = {"role": role}
    fw_state = {"ok": True}

    def _refresh_fw_state() -> None:
        fw_state["ok"] = firewall_rules_present()

    threading.Thread(target=_refresh_fw_state, daemon=True).start()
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
        "peers": [],
    }
    init_net = network_modes_status()
    init_rec = init_net.get("recommended_mode", "none")
    init_mode = init_rec if init_rec in ("lan", "wifi") else "wifi"

    net_cache: dict[str, Any] = {
        "net": init_net,
        "ts": time.monotonic(),
        "selected_mode": init_mode,
        "user_picked": False,
        "refreshing": False,
        "ready": True,
    }
    peer_cache: dict[str, Any] = {
        "peers": [],
        "ts": 0.0,
        "scanning": False,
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
            cur_mode = net_cache["selected_mode"]
            other_mode = "wifi" if cur_mode == "lan" else "lan"
            if (
                not net_cache["user_picked"]
                and not net[cur_mode]["available"]
                and net[other_mode]["available"]
            ):
                net_cache["selected_mode"] = other_mode
        except Exception:
            pass
        finally:
            net_cache["refreshing"] = False

    peers_lock = threading.Lock()

    def _load_saved_peers() -> dict[str, dict[str, Any]]:
        if not peers_file.exists():
            return {}
        try:
            raw = json.loads(peers_file.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return {str(k): dict(v) for k, v in raw.items() if isinstance(v, dict)}
        except Exception:  # noqa: BLE001
            pass
        return {}

    saved_peers: dict[str, dict[str, Any]] = _load_saved_peers()

    def _persist_peers() -> None:
        try:
            peers_file.parent.mkdir(parents=True, exist_ok=True)
            peers_file.write_text(json.dumps(saved_peers, indent=2), encoding="utf-8")
        except OSError:
            pass

    def _update_live_peers(live_list: list[dict[str, Any]]) -> None:
        now_str = time.strftime("%H:%M")
        with peers_lock:
            for p in live_list:
                ip = str(p.get("ip", "")).strip()
                if not ip:
                    continue
                cur = saved_peers.get(ip, {})
                live_host = str(p.get("hostname") or "").strip()
                prev_remote = str(cur.get("remote_name") or cur.get("hostname") or "").strip()
                # Never overwrite a real remote name with a raw IP
                remote_name = live_host if (live_host and live_host != ip) else (prev_remote or ip)
                custom_name = str(cur.get("custom_name") or "").strip()
                saved_peers[ip] = {
                    "ip": ip,
                    "port": int(p.get("port") or LANSHARE_TCP_PORT),
                    "remote_name": remote_name,
                    "custom_name": custom_name,
                    "hostname": custom_name or remote_name or ip,
                    "transport": str(p.get("transport") or cur.get("transport") or "wifi"),
                    "last_seen": now_str,
                    "archived": bool(cur.get("archived", False)),
                    "locked": bool(cur.get("locked", False)),
                }
            if live_list:
                _persist_peers()

    def _merged_peers_list() -> list[dict[str, Any]]:
        live_map = {str(p.get("ip", "")).strip(): p for p in peer_cache.get("peers", []) if p.get("ip")}
        out: list[dict[str, Any]] = []
        with peers_lock:
            all_ips = list(live_map.keys()) + [ip for ip in saved_peers.keys() if ip not in live_map]
            for ip in all_ips:
                lp = live_map.get(ip)
                sp = saved_peers.get(ip, {})
                custom_name = str(sp.get("custom_name") or "").strip()
                remote_name = str((lp or {}).get("hostname") or sp.get("remote_name") or sp.get("hostname") or ip).strip()
                disp = custom_name or remote_name or ip
                if lp:
                    out.append({
                        **lp,
                        "hostname": disp,
                        "remote_name": remote_name,
                        "custom_name": custom_name,
                        "online": True,
                        "last_seen": sp.get("last_seen") or time.strftime("%H:%M"),
                        "archived": bool(sp.get("archived", False)),
                        "locked": bool(sp.get("locked", False)),
                    })
                elif sp:
                    out.append({
                        **sp,
                        "hostname": disp,
                        "remote_name": remote_name,
                        "custom_name": custom_name,
                        "online": False,
                    })
        return out

    def _refresh_peers(mode_norm: str = "all") -> list[dict[str, Any]]:
        if peer_cache["scanning"]:
            return list(peer_cache["peers"])
        peer_cache["scanning"] = True
        try:
            peers = discover_peers(timeout=1.4, port=LANSHARE_UDP_PORT, mode=mode_norm)
            peer_cache["peers"] = peers
            peer_cache["ts"] = time.monotonic()
            _update_live_peers(peers)
            return peers
        except Exception:
            return list(peer_cache["peers"])
        finally:
            peer_cache["scanning"] = False

    def _bg_peer_loop() -> None:
        while True:
            try:
                if not tx_state["active"]:
                    _refresh_peers(net_cache.get("selected_mode", "all"))
            except Exception:
                pass
            time.sleep(5.0)

    threading.Thread(target=_refresh_net, daemon=True).start()
    if enable_bg_discovery:
        threading.Thread(target=_bg_peer_loop, daemon=True).start()

    app = FastAPI(title="LANShare UI")
    wdir = web_dir()
    ui_version = ui_asset_hash(wdir)
    app.mount("/static", StaticFiles(directory=str(wdir)), name="static")
    app.state.rx = rx

    @app.middleware("http")
    async def _no_cache_headers(request: Request, call_next):
        resp = await call_next(request)
        resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        resp.headers["Pragma"] = "no-cache"
        resp.headers["Expires"] = "0"
        return resp

    def _make_favicon_png() -> bytes:
        w, h = 16, 16
        raw = (b"\x00" + (b"\x02\x84\xc7\xff" * w)) * h
        def _chunk(tag: bytes, data: bytes) -> bytes:
            return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)
        ihdr = struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0)
        return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", zlib.compress(raw)) + _chunk(b"IEND", b"")

    favicon_png = _make_favicon_png()

    @app.get("/")
    def index():
        html = (wdir / "lanshare.html").read_text(encoding="utf-8")
        html = html.replace("/static/lanshare.css", f"/static/lanshare.css?v={ui_version}")
        html = html.replace("/favicon.ico", f"/favicon.ico?v={ui_version}")
        return HTMLResponse(content=html)

    @app.get("/favicon.ico")
    def favicon():
        return Response(content=favicon_png, media_type="image/png")

    @app.get("/.well-known/appspecific/com.chrome.devtools.json")
    def devtools_well_known():
        return {}

    @app.get("/local/lanshare/discover")
    def discover(mode: str = "all"):
        mode_norm = mode if mode in ("lan", "wifi", "all") else "all"
        _refresh_net(force=False)
        net = net_cache["net"]
        peers = discover_peers(timeout=2.0, port=LANSHARE_UDP_PORT, mode=mode_norm)
        peer_cache["peers"] = peers
        peer_cache["ts"] = time.monotonic()
        _update_live_peers(peers)
        warning = ""
        if mode_norm in ("lan", "wifi") and not net[mode_norm]["available"]:
            warning = net[mode_norm]["issue"]
        return {"mode": mode_norm, "peers": _merged_peers_list(), "network": net, "warning": warning}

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
        if body.action in ("firewall", "wizard") and not body.dry_run:
            fw_state["ok"] = firewall_rules_present()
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
            with socket.create_connection((ip, body.port), timeout=2.0) as s:
                s.settimeout(2.0)
                try:
                    send_frame(s, FT_PING, b"")
                    s.recv(128)
                except OSError:
                    pass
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

    def _path_meta(p_str: str) -> dict[str, Any]:
        if not p_str:
            return {"path": ""}
        p = Path(p_str)
        is_dir = p.is_dir()
        size_b = 0
        file_cnt = 1
        try:
            if is_dir:
                files = [f for f in p.rglob("*") if f.is_file()]
                file_cnt = len(files)
                size_b = sum(f.stat().st_size for f in files)
            elif p.exists():
                size_b = p.stat().st_size
        except OSError:
            pass
        return {
            "path": p_str,
            "name": p.name,
            "is_dir": is_dir,
            "size_bytes": size_b,
            "file_count": file_cnt,
            "ext": "FOLDER" if is_dir else (p.suffix.lstrip(".").upper() or "FILE"),
        }

    @app.post("/local/lanshare/pick-file")
    def pick_file():
        return _path_meta(_pick_dialog(folder=False))

    @app.post("/local/lanshare/pick-folder")
    def pick_folder():
        return _path_meta(_pick_dialog(folder=True))

    @app.post("/local/lanshare/save-dir")
    def set_save_dir(body: PathBody):
        p = Path(body.path)
        p.mkdir(parents=True, exist_ok=True)
        rx.save_dir = p
        return {"save_dir": str(p)}

    @app.post("/local/lanshare/open-save")
    def open_save():
        try:
            opened = _open_folder_windows(rx.save_dir)
            return {"ok": True, "path": opened}
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=500, detail=f"Could not open save folder: {exc}") from exc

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

    def _parse_targets(
        target_ip: str = "",
        target_ips: list[str] | None = None,
        targets: list[dict[str, Any]] | None = None,
        default_port: int = LANSHARE_TCP_PORT,
    ) -> list[tuple[str, int]]:
        raw: list[tuple[str, int]] = []
        for item in targets or []:
            ip = str(item.get("ip", "")).strip()
            pt = int(item.get("port") or default_port)
            if ip:
                raw.append((ip, pt))
        for ip in target_ips or []:
            s = str(ip).strip()
            if s:
                raw.append((s, int(default_port)))
        if target_ip.strip():
            raw.append((target_ip.strip(), int(default_port)))
        if not raw:
            raise HTTPException(status_code=400, detail="Receiver IP is missing. Scan for peers or enter a valid IPv4 address.")
        out: list[tuple[str, int]] = []
        seen: set[tuple[str, int]] = set()
        for ip, pt in raw:
            if not valid_ipv4(ip):
                raise HTTPException(status_code=400, detail=f"Invalid Receiver IPv4 address: {ip!r}")
            if (ip, pt) not in seen:
                seen.add((ip, pt))
                out.append((ip, pt))
        return out

    @app.post("/local/lanshare/send")
    def start_send(body: SendBody):
        resolved_targets = _parse_targets(body.target_ip, body.target_ips, body.targets, body.port)
        mode = body.mode if body.mode in ("lan", "wifi") else net_cache["selected_mode"]

        src = Path(body.path.strip())
        if not body.path.strip() or not src.exists():
            raise HTTPException(status_code=400, detail=f"File or folder not found: {body.path}")

        _refresh_net(force=False)
        net = net_cache["net"]
        if any(not ip.startswith("127.") for ip, _ in resolved_targets) and not net[mode]["available"]:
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
            "file": src.name if len(resolved_targets) == 1 else f"{src.name} ({len(resolved_targets)} devices)",
            "mode": mode,
            "synced": False,
            "done_msg": "",
            "ok": True,
            "peers": [
                {
                    "ip": ip, "port": pt, "stage": "connecting", "percent": 0.0,
                    "mbps": 0.0, "sent_bytes": 0, "total_bytes": 1, "synced": False, "ok": True, "error": "",
                }
                for ip, pt in resolved_targets
            ],
        })

        def _worker() -> None:
            try:
                def _detail(info: dict[str, Any]) -> None:
                    upd: dict[str, Any] = {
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
                    }
                    if "peers" in info:
                        upd["peers"] = info["peers"]
                    tx_state.update(upd)

                res = send_path_multi(
                    resolved_targets,
                    src,
                    history_file,
                    compress=body.compress,
                    mode=mode,
                    progress_detail_cb=_detail,
                    sender_name=profile_state["display_name"],
                )
                n_ok = len(res.get("succeeded", []))
                n_tot = len(resolved_targets)
                done_prefix = (
                    f"Sent {res['item']}"
                    if n_tot == 1
                    else f"Sent {res['item']} to {n_ok}/{n_tot} devices"
                )
                tx_state.update({
                    "active": False,
                    "stage": "complete",
                    "percent": 100.0,
                    "remaining_bytes": 0,
                    "eta_s": 0,
                    "ok": bool(res.get("all_ok", True)),
                    "synced": True,
                    "peers": res.get("peers", tx_state["peers"]),
                    "done_msg": (
                        f"{done_prefix} ({res['files']} files, "
                        f"{res['total_bytes']/(1024*1024):.2f} MB) @ {res['mbps']} MB/s in {res['elapsed_s']}s"
                    ),
                })
                append_message(msg_file, {
                    "id": uuid.uuid4().hex[:12],
                    "kind": "file",
                    "direction": "out",
                    "peer": ", ".join(ip for ip, _ in resolved_targets),
                    "sender_name": profile_state["display_name"],
                    "text": f"Sent {res['item']}",
                    "file_name": res["item"],
                    "file_count": res["files"],
                    "total_bytes": res["total_bytes"],
                    "mbps": res["mbps"],
                    "file_path": str(src),
                    "targets": [{"ip": ip, "port": pt} for ip, pt in resolved_targets],
                    "ts": time.strftime("%H:%M:%S"),
                    "mode": mode,
                    "ok": True,
                })
            except Exception as exc:  # noqa: BLE001
                tx_state.update({
                    "active": False,
                    "stage": "error",
                    "ok": False,
                    "done_msg": f"ERROR: {exc}",
                })

        threading.Thread(target=_worker, daemon=True).start()
        return {"started": True, "mode": mode, "target_count": len(resolved_targets)}

    @app.post("/local/lanshare/chat/send")
    def chat_send(body: ChatSendBody):
        clean_text = body.text.strip()
        clean_voice = body.voice_b64.strip()
        if not clean_text and not clean_voice:
            raise HTTPException(status_code=400, detail="Message text or voice note cannot be empty.")
        if len(clean_voice) > 4_000_000:
            raise HTTPException(status_code=400, detail="Voice note is too large (max ~3 MB).")
        resolved_targets = _parse_targets(body.target_ip, body.target_ips, body.targets, body.port)
        mode = body.mode if body.mode in ("lan", "wifi") else net_cache["selected_mode"]
        _refresh_net(force=False)
        net = net_cache["net"]
        if any(not ip.startswith("127.") for ip, _ in resolved_targets) and not net[mode]["available"]:
            raise HTTPException(status_code=400, detail=net[mode]["issue"])
        entry = send_chat_message(
            resolved_targets,
            clean_text,
            msg_file,
            mode=mode,
            sender_name=profile_state["display_name"],
            voice_b64=clean_voice,
            voice_mime=body.voice_mime or "audio/webm",
            voice_sec=float(body.voice_sec or 0.0),
            reply_to=body.reply_to,
        )
        return {
            "ok": entry["ok"],
            "message": entry,
            "delivered": entry.get("delivered", []),
            "failed": entry.get("failed", []),
        }

    @app.post("/local/lanshare/chat/clear")
    def chat_clear():
        rx.clear_messages()
        return {"ok": True}

    @app.post("/local/lanshare/chat/edit")
    def chat_edit(body: ChatEditBody):
        if not body.text.strip():
            raise HTTPException(status_code=400, detail="Edited message cannot be empty.")
        ok = edit_message(msg_file, body.id, body.text)
        if not ok:
            raise HTTPException(status_code=404, detail="Message not found.")
        if body.targets:
            tlist = [(str(t.get("ip", "")).strip(), int(t.get("port") or LANSHARE_TCP_PORT))
                     for t in body.targets if str(t.get("ip", "")).strip()]
            if tlist:
                send_chat_control(tlist, "edit", body.id, body.text.strip())
        return {"ok": True}

    @app.post("/local/lanshare/chat/delete")
    def chat_delete(body: ChatDeleteBody):
        ok = delete_message(msg_file, body.id)
        if not ok:
            raise HTTPException(status_code=404, detail="Message not found.")
        if body.for_everyone and body.targets:
            tlist = [(str(t.get("ip", "")).strip(), int(t.get("port") or LANSHARE_TCP_PORT))
                     for t in body.targets if str(t.get("ip", "")).strip()]
            if tlist:
                send_chat_control(tlist, "delete", body.id)
        return {"ok": True}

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

    @app.post("/local/lanshare/profile")
    def set_profile(body: ProfileBody):
        clean = body.display_name.strip()[:40]
        if not clean:
            raise HTTPException(status_code=400, detail="Display name cannot be empty.")
        profile_state["display_name"] = clean
        try:
            profile_file.parent.mkdir(parents=True, exist_ok=True)
            profile_file.write_text(
                json.dumps({"display_name": clean, "lock_pin": profile_state.get("lock_pin", "")}),
                encoding="utf-8",
            )
        except OSError:
            pass
        return {"ok": True, "display_name": clean}

    @app.post("/local/lanshare/peer/state")
    def set_peer_state(body: PeerStateBody):
        ip = body.ip.strip()
        if not ip:
            raise HTTPException(status_code=400, detail="Peer IP is required.")
        with peers_lock:
            cur = saved_peers.get(ip, {
                "ip": ip,
                "port": int(body.port or LANSHARE_TCP_PORT),
                "hostname": body.hostname or ip,
                "transport": net_cache.get("selected_mode", "wifi"),
                "last_seen": time.strftime("%H:%M"),
                "archived": False,
                "locked": False,
            })
            if body.archived is not None:
                cur["archived"] = bool(body.archived)
            if body.locked is not None:
                cur["locked"] = bool(body.locked)
            if body.custom_name is not None:
                cur["custom_name"] = body.custom_name.strip()[:40]
            if body.hostname and not cur.get("remote_name"):
                cur["remote_name"] = body.hostname
            cur["hostname"] = cur.get("custom_name") or cur.get("remote_name") or ip
            saved_peers[ip] = cur
            _persist_peers()
        return {"ok": True, "peer": cur}

    @app.post("/local/lanshare/lock-pin")
    def set_lock_pin(body: LockPinBody):
        pin = body.pin.strip()[:12]
        if not pin:
            raise HTTPException(status_code=400, detail="PIN cannot be empty.")
        profile_state["lock_pin"] = pin
        try:
            profile_file.parent.mkdir(parents=True, exist_ok=True)
            profile_file.write_text(
                json.dumps({"display_name": profile_state["display_name"], "lock_pin": pin}),
                encoding="utf-8",
            )
        except OSError:
            pass
        return {"ok": True, "has_lock_pin": True}

    @app.post("/local/lanshare/unlock")
    def verify_lock_pin(body: LockPinBody):
        saved = profile_state.get("lock_pin", "")
        if not saved or body.pin.strip() == saved:
            return {"ok": True}
        raise HTTPException(status_code=403, detail="Incorrect PIN.")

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
        if body.action in ("firewall", "wizard") and not body.dry_run:
            fw_state["ok"] = firewall_rules_present()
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
            "ui_version": ui_version,
            "role": role_state["role"],
            "display_name": profile_state["display_name"],
            "has_lock_pin": bool(profile_state.get("lock_pin")),
            "is_admin": is_admin(),
            "firewall_ok": fw_state["ok"],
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
            "messages": rx.get_messages(),
            "peers": _merged_peers_list(),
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
    app = create_lanshare_ui_app(auto_start_rx=True, role=args.role)
    if not args.no_browser:
        v_tag = ui_asset_hash()
        threading.Timer(0.8, lambda: open_app_window(f"http://127.0.0.1:{ui_port}/?v={v_tag}")).start()
        if os.name == "nt":
            def _auto_firewall() -> None:
                if not firewall_rules_present():
                    if is_admin():
                        run_netsetup_action(action="firewall", role="both")
                    else:
                        _run_elevated_netsetup({"action": "firewall", "role": "both"})
            threading.Thread(target=_auto_firewall, daemon=True).start()
    uvicorn.run(app, host="127.0.0.1", port=ui_port, log_level="warning", log_config=None)
    return 0


if __name__ == "__main__":
    sys.exit(main())
