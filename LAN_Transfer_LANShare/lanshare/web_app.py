"""LANShare Flask Web UI app (Desktop + Mobile LAN 0.0.0.0:8446 & Vercel Cloud Mode)."""

from __future__ import annotations

import argparse
import ctypes
import ctypes.wintypes
import hashlib
import io
import json
import mimetypes
import os
import re
import socket
import struct
import subprocess
import sys
import tempfile
import threading
import time
import uuid
import zlib
from functools import wraps
from pathlib import Path
from typing import Any
from urllib.parse import quote

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from flask import Flask, Response, jsonify, make_response, request, send_file, send_from_directory
from werkzeug.utils import secure_filename

from lanshare.cloud_room import (
    CLOUD_HUB, InMemoryCloudHub, PolicyError, sanitize_avatar_url, sanitize_client_id, wifi_room_for_ip,
)
from lanshare.super_admin import ADMIN_API_PREFIX, ADMIN_PORTAL_PATH, SUPER_ADMIN, SuperAdminManager
from lanshare.engine import (
    LanShareReceiver, append_message, delete_message, edit_message,
    read_history, send_chat_control, send_chat_message, send_path_multi,
)
from lanshare.protocol import FT_PING, LANSHARE_TCP_PORT, LANSHARE_UDP_PORT, discover_peers, send_frame
from shared.netinfo import network_modes_status, same_subnet, valid_ipv4
from shared.web_launcher import open_app_window, web_dir
from tools.netsetup import firewall_rules_present, is_admin, run_netsetup_action


def is_cloud_env() -> bool:
    return bool(os.environ.get("VERCEL") or os.environ.get("LANSHARE_CLOUD"))


def ui_asset_hash(wdir: Path | None = None) -> str:
    """Return deterministic hash of bundled UI HTML/CSS to bust stale browser caches on upgrade."""
    d = wdir or web_dir()
    h = hashlib.sha256()
    for name in ("lanshare.html", "lanshare.css"):
        p = d / name
        if p.exists():
            h.update(p.read_bytes())
    return h.hexdigest()[:10]


_B64_RE = re.compile(r"^[A-Za-z0-9+/=\s]+$")


def _clean_voice_b64(raw: Any) -> str:
    s = str(raw or "").strip()
    if not s:
        return ""
    if not _B64_RE.match(s):
        return ""
    return re.sub(r"\s+", "", s)


def _clean_reply_to(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    return {
        "id": sanitize_client_id(raw.get("id") or ""),
        "sender": str(raw.get("sender") or "")[:60],
        "text": str(raw.get("text") or "")[:300],
    }


def _safe_float(val: Any, default: float = 0.0) -> float:
    try:
        return float(val) if val not in (None, "") else default
    except (TypeError, ValueError):
        return default


def _safe_int(val: Any, default: int = 0) -> int:
    try:
        return int(val) if val not in (None, "") else default
    except (TypeError, ValueError):
        return default


def _err(status: int, detail: str):
    return jsonify({"detail": detail}), status


def _jbody() -> dict[str, Any]:
    data = request.get_json(silent=True)
    return data if isinstance(data, dict) else {}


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
    SWP_FLAGS = 0x0043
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
    cloud_mode: bool | None = None,
    cloud_hub: InMemoryCloudHub | None = None,
    admin_mgr: SuperAdminManager | None = None,
) -> Flask:
    hub = cloud_hub if cloud_hub is not None else CLOUD_HUB
    admin = admin_mgr if admin_mgr is not None else SUPER_ADMIN
    in_cloud = is_cloud_env() if cloud_mode is None else bool(cloud_mode)
    role = role if role in ("both", "server", "client") else "both"
    if in_cloud:
        auto_start_rx = False
        enable_bg_discovery = False
    else:
        if auto_start_rx is None:
            auto_start_rx = role in ("both", "server")
        if enable_bg_discovery is None:
            enable_bg_discovery = bool(auto_start_rx)

    if in_cloud:
        base = Path(tempfile.gettempdir()) / "lanshare_cloud"
        data_dir = base
    else:
        base = base_dir or (Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else ROOT)
        if base_dir is not None:
            data_dir = base
        else:
            data_dir = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "LANShare"
            data_dir.mkdir(parents=True, exist_ok=True)

    save_dir = base / "LANShare_Received"
    history_file = data_dir / "lanshare_history.json"
    msg_file = data_dir / "lanshare_messages.json"
    peers_file = data_dir / "lanshare_peers.json"
    profile_file = data_dir / "lanshare_profile.json"
    legacy_profile = base / "lanshare_profile.json"

    default_name = "Cloud Device" if in_cloud else socket.gethostname()
    saved_pin = ""
    saved_avatar = ""
    if not in_cloud:
        for pf in (profile_file, legacy_profile):
            try:
                if pf.exists():
                    pdata = json.loads(pf.read_text(encoding="utf-8"))
                    if isinstance(pdata, dict):
                        if str(pdata.get("display_name", "")).strip():
                            default_name = str(pdata["display_name"]).strip()[:40]
                        if str(pdata.get("lock_pin", "")).strip():
                            saved_pin = str(pdata["lock_pin"]).strip()[:12]
                        if str(pdata.get("avatar_url", "")).strip():
                            saved_avatar = sanitize_avatar_url(pdata.get("avatar_url"))
                        break
            except Exception:  # noqa: BLE001
                pass
    profile_state = {"display_name": default_name, "lock_pin": saved_pin, "avatar_url": saved_avatar}

    rx = LanShareReceiver(
        save_dir=save_dir,
        history_file=history_file,
        msg_file=msg_file,
        display_name_fn=lambda: profile_state["display_name"],
    )
    if auto_start_rx and not in_cloud:
        try:
            rx.start()
        except OSError:
            pass

    role_state = {"role": role}
    fw_state = {"ok": True}
    picked_preview_paths: set[str] = set()
    if not in_cloud:
        threading.Thread(target=lambda: fw_state.update({"ok": firewall_rules_present()}), daemon=True).start()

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
        "mode": "cloud" if in_cloud else "lan",
        "synced": False,
        "done_msg": "",
        "ok": True,
        "peers": [],
    }

    if in_cloud:
        init_net = {
            "lan": {"available": False, "ip": "", "prefix": 24, "issue": "Cloud mode"},
            "wifi": {"available": False, "ip": "", "prefix": 24, "issue": "Cloud mode"},
            "recommended_mode": "cloud",
        }
        init_mode = "cloud"
    else:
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
        if in_cloud or mode == "cloud":
            return {"level": "ok", "title": "Cloud Room Ready", "message": "", "action_mode": ""}
        if not net_cache["ready"]:
            return {"level": "info", "title": "Checking Network", "message": "", "action_mode": ""}
        lan = net["lan"]
        wifi = net["wifi"]
        if mode == "lan":
            if lan["available"]:
                return {"level": "ok", "title": "Direct LAN Ready", "message": "", "action_mode": ""}
            if wifi["available"]:
                return {"level": "warn", "title": "LAN Cable Not Connected", "message": lan["issue"], "action_mode": "wifi"}
            return {"level": "err", "title": "No Network / IP Connected", "message": f"{lan['issue']} {wifi['issue']}", "action_mode": ""}
        if wifi["available"]:
            return {"level": "ok", "title": "Same Wi-Fi Ready", "message": "", "action_mode": ""}
        if lan["available"]:
            return {"level": "warn", "title": "Wi-Fi Not Connected", "message": wifi["issue"], "action_mode": "lan"}
        return {"level": "err", "title": "No Network / IP Connected", "message": f"{wifi['issue']} {lan['issue']}", "action_mode": ""}

    def _refresh_net(force: bool = False) -> None:
        if in_cloud or (net_cache["refreshing"] and not force):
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
            if not net_cache["user_picked"] and not net[cur_mode]["available"] and net[other_mode]["available"]:
                net_cache["selected_mode"] = other_mode
        except Exception:
            pass
        finally:
            net_cache["refreshing"] = False

    peers_lock = threading.Lock()

    def _load_saved_peers() -> dict[str, dict[str, Any]]:
        if in_cloud or not peers_file.exists():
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
        if in_cloud:
            return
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
        if in_cloud or peer_cache["scanning"]:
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

    if not in_cloud:
        threading.Thread(target=_refresh_net, daemon=True).start()
        if enable_bg_discovery:
            threading.Thread(target=_bg_peer_loop, daemon=True).start()

    wdir = web_dir()
    ui_version = ui_asset_hash(wdir)
    app = Flask("lanshare", static_folder=str(wdir), static_url_path="/static")
    app.config["MAX_CONTENT_LENGTH"] = 128 * 1024 * 1024
    app.rx = rx  # type: ignore[attr-defined]

    @app.after_request
    def _no_cache_headers(resp: Response) -> Response:
        resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        resp.headers["Pragma"] = "no-cache"
        resp.headers["Expires"] = "0"
        return resp

    def _make_favicon_png() -> bytes:
        w, h = 16, 16
        raw = (b"\x00" + (b"\x00\x80\x69\xff" * w)) * h

        def _chunk(tag: bytes, data: bytes) -> bytes:
            return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

        ihdr = struct.pack(">IIBBBBB", w, h, 8, 6, 0, 0, 0)
        return b"\x89PNG\r\n\x1a\n" + _chunk(b"IHDR", ihdr) + _chunk(b"IDAT", zlib.compress(raw)) + _chunk(b"IEND", b"")

    favicon_png = _make_favicon_png()
    _base_html_template = (wdir / "lanshare.html").read_text(encoding="utf-8")
    _base_html_template = _base_html_template.replace("/static/lanshare.css", f"/static/lanshare.css?v={ui_version}")
    _base_html_template = _base_html_template.replace("/favicon.ico", f"/favicon.ico?v={ui_version}")
    if in_cloud:
        _base_html_template = _base_html_template.replace("<body>", '<body class="cloud-mode">', 1)

    def _render_ui_html(admin_portal: bool = False) -> Response:
        allow_api = admin_portal or bool(_current_admin())
        boot_wifi_room = ""
        boot_wifi_name = ""
        boot_client_ip = ""
        if in_cloud:
            boot_client_ip = _client_ip()
            pol = admin.get_policies()
            org_room = str(pol.get("default_org_room") or "").strip().upper()
            org_name = str(pol.get("default_org_name") or "").strip()
            if org_room:
                boot_wifi_room = org_room
                boot_wifi_name = org_name or hub.get_room_display_name(org_room)
            elif boot_client_ip:
                boot_wifi_room, boot_wifi_name = hub.resolve_wifi_room_with_name(boot_client_ip)
        boot_js = (
            f"window.__LS_VERSION__={json.dumps(ui_version)};"
            f"window.__SA_PORTAL__={'true' if admin_portal else 'false'};"
            f"window.__SA_API__={json.dumps(ADMIN_API_PREFIX if allow_api else '')};"
            f"window.__LS_WIFI_ROOM__={json.dumps(boot_wifi_room)};"
            f"window.__LS_WIFI_NAME__={json.dumps(boot_wifi_name)};"
            f"window.__LS_CLIENT_IP__={json.dumps(boot_client_ip)};"
        )
        html = _base_html_template.replace("/*__LANSHARE_ADMIN_BOOT__*/", boot_js, 1)
        resp = make_response(html)
        resp.mimetype = "text/html"
        if admin_portal:
            resp.headers["X-Robots-Tag"] = "noindex, nofollow"
        return resp

    @app.get("/")
    def index():
        return _render_ui_html(admin_portal=False)

    @app.get(ADMIN_PORTAL_PATH)
    @app.get(ADMIN_PORTAL_PATH + "/")
    def super_admin_portal():
        return _render_ui_html(admin_portal=True)

    @app.get("/favicon.ico")
    def favicon():
        return Response(favicon_png, mimetype="image/png")

    @app.get("/manifest.json")
    @app.get("/manifest.webmanifest")
    def manifest():
        resp = jsonify({
            "id": "/",
            "name": "LANShare – Offline Chat & File Transfer",
            "short_name": "LANShare",
            "description": "Fast file transfer, chat, voice and video calls over Wi-Fi, LAN or cloud rooms.",
            "start_url": "/",
            "scope": "/",
            "display": "standalone",
            "orientation": "any",
            "background_color": "#0b141a",
            "theme_color": "#008069",
            "categories": ["productivity", "utilities", "social"],
            "icons": [
                {"src": "/static/icons/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
                {"src": "/static/icons/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any"},
                {"src": "/static/icons/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "maskable"},
                {"src": "/static/icons/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "maskable"},
            ],
        })
        resp.mimetype = "application/manifest+json"
        return resp

    _SW_JS = (
        "const VERSION=" + json.dumps(ui_version) + ";\n"
        "const CACHE='lanshare-shell-' + VERSION;\n"
        "self.addEventListener('install',e=>{self.skipWaiting();"
        "e.waitUntil(caches.open(CACHE).then(c=>c.add(new Request('/',{cache:'reload'}))).catch(()=>{}));});\n"
        "self.addEventListener('activate',e=>{e.waitUntil(caches.keys().then(ks=>Promise.all("
        "ks.filter(k=>k!==CACHE).map(k=>caches.delete(k)))).then(()=>self.clients.claim())"
        ".then(()=>self.clients.matchAll({type:'window'}).then(cs=>cs.forEach(w=>w.postMessage({type:'LS_SW_UPDATED',version:VERSION})))));});\n"
        "self.addEventListener('message',e=>{if(e.data&&e.data.type==='SKIP_WAITING')self.skipWaiting();});\n"
        "self.addEventListener('fetch',e=>{const r=e.request;if(r.method!=='GET')return;"
        "const u=new URL(r.url);if(u.origin!==location.origin||u.pathname.startsWith('/api/')"
        "||u.pathname.startsWith('/local/')||u.pathname.startsWith('/_ops/')||u.pathname.startsWith('/portal/'))return;"
        "const req=r.mode==='navigate'?new Request(r.url,{cache:'reload'}):r;"
        "e.respondWith(fetch(req).then(res=>{if(r.mode==='navigate'&&res.ok){const cp=res.clone();"
        "caches.open(CACHE).then(c=>c.put('/',cp));}return res;})"
        ".catch(()=>caches.match(r.mode==='navigate'?'/':r).then(m=>m||Response.error())));});\n"
    )

    @app.get("/sw.js")
    def service_worker():
        resp = Response(_SW_JS, mimetype="application/javascript")
        resp.headers["Service-Worker-Allowed"] = "/"
        resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        return resp

    @app.get("/api/version")
    def app_version():
        return jsonify({"ok": True, "version": ui_version})

    @app.get("/.well-known/appspecific/com.chrome.devtools.json")
    def devtools_well_known():
        return jsonify({})

    # ------------------------------------------------------------------
    # Request Helpers, Super Admin Auth & Security Guards
    # ------------------------------------------------------------------

    def _client_ip() -> str:
        return (
            request.headers.get("X-Forwarded-For", "").split(",")[0].strip()
            or request.headers.get("X-Real-IP", "").strip()
            or request.remote_addr
            or ""
        )

    def _is_loopback() -> bool:
        ip = (request.remote_addr or "").strip()
        return ip in ("127.0.0.1", "::1", "localhost", "")

    def _require_local_host():
        if not in_cloud and not _is_loopback():
            return _err(403, "This host action is restricted to localhost.")
        return None

    def _extract_admin_token() -> str:
        auth = request.headers.get("Authorization", "").strip()
        if auth.lower().startswith("bearer "):
            return auth[7:].strip()
        return (request.cookies.get("lanshare_sa_token") or "").strip()

    def _current_admin() -> dict[str, Any] | None:
        tok = _extract_admin_token()
        if not tok:
            return None
        return admin.verify_token(tok)

    def _require_super_admin(fn):
        @wraps(fn)
        def _wrapped(*args, **kwargs):
            claims = _current_admin()
            if not claims:
                return _err(401, "Super Admin authentication required.")
            return fn(*args, **kwargs)
        return _wrapped

    # ------------------------------------------------------------------
    # Super Admin Console & Governance Endpoints (Secret Prefix)
    # ------------------------------------------------------------------

    @app.post(f"{ADMIN_API_PREFIX}/login")
    def admin_login():
        body = _jbody()
        ok, res = admin.login(
            str(body.get("username") or ""),
            str(body.get("password") or ""),
            client_ip=_client_ip(),
        )
        if not ok:
            return _err(int(res.get("status", 401)), str(res.get("error", "Unauthorized")))
        resp = make_response(jsonify(res))
        resp.set_cookie(
            "lanshare_sa_token",
            res["token"],
            max_age=int(res["expires_in"]),
            httponly=True,
            samesite="Lax",
            secure=bool(request.is_secure or os.environ.get("VERCEL")),
        )
        return resp

    @app.post(f"{ADMIN_API_PREFIX}/logout")
    def admin_logout():
        tok = _extract_admin_token()
        if tok:
            admin.logout(tok, actor_ip=_client_ip())
        resp = make_response(jsonify({"ok": True}))
        resp.delete_cookie("lanshare_sa_token")
        return resp

    @app.get(f"{ADMIN_API_PREFIX}/me")
    def admin_me():
        claims = _current_admin()
        if not claims:
            return jsonify({"authenticated": False, "role": None})
        return jsonify({
            "authenticated": True,
            "username": claims.get("sub", admin.username),
            "role": "super_admin",
            "exp": claims.get("exp"),
            "capabilities": admin.capabilities(),
        })

    @app.post(f"{ADMIN_API_PREFIX}/password")
    @_require_super_admin
    def admin_change_password():
        body = _jbody()
        ok, msg = admin.change_password(
            str(body.get("current_password") or ""),
            str(body.get("new_password") or ""),
            actor_ip=_client_ip(),
        )
        if not ok:
            return _err(400, msg)
        return jsonify({"ok": True, "message": msg})

    @app.get(f"{ADMIN_API_PREFIX}/overview")
    @_require_super_admin
    def admin_overview():
        metrics = hub.get_metrics(admin_mgr=admin)
        bans = admin.list_bans()
        adm_ip = _client_ip()
        return jsonify({
            "ok": True,
            "mode": "cloud" if in_cloud else "local",
            "uptime_seconds": admin.uptime_seconds,
            "admin_user": admin.username,
            "admin_ip": adm_ip,
            "admin_wifi_room": wifi_room_for_ip(adm_ip) if adm_ip else "",
            "metrics": {**metrics, "ban_count": len(bans)},
            "policies": admin.get_policies(),
            "capabilities": admin.capabilities(),
        })

    @app.get(f"{ADMIN_API_PREFIX}/settings")
    @_require_super_admin
    def admin_get_settings():
        return jsonify({"ok": True, "policies": admin.get_policies()})

    @app.post(f"{ADMIN_API_PREFIX}/settings")
    @_require_super_admin
    def admin_update_settings():
        updated = admin.update_policies(_jbody(), actor_ip=_client_ip())
        return jsonify({"ok": True, "policies": updated})

    @app.get(f"{ADMIN_API_PREFIX}/rooms")
    @_require_super_admin
    def admin_list_rooms():
        adm_ip = _client_ip()
        adm_wifi = wifi_room_for_ip(adm_ip) if adm_ip else ""
        return jsonify({
            "ok": True,
            "admin_ip": adm_ip,
            "admin_wifi_room": adm_wifi,
            "rooms": hub.list_all_rooms(admin_mgr=admin, admin_room=adm_wifi, admin_ip=adm_ip),
        })

    @app.post(f"{ADMIN_API_PREFIX}/rooms/create")
    @_require_super_admin
    def admin_create_room():
        body = _jbody()
        room = hub.create_managed_room(
            room_code=str(body.get("code") or ""),
            locked=bool(body.get("locked", False)),
            frozen=bool(body.get("frozen", False)),
            description=str(body.get("description") or ""),
            display_name=str(body.get("display_name") or ""),
        )
        admin.log_audit(
            "room.create",
            room["code"],
            f"locked={room['locked']} frozen={room['frozen']}",
            actor_ip=_client_ip(),
        )
        return jsonify({"ok": True, "room": room})

    @app.get(f"{ADMIN_API_PREFIX}/rooms/<room_code>")
    @_require_super_admin
    def admin_room_detail(room_code: str):
        detail = hub.get_room_detail(room_code, admin_mgr=admin)
        if not detail:
            return _err(404, f"Room {room_code.upper()} not found.")
        return jsonify({"ok": True, "room": detail})

    @app.post(f"{ADMIN_API_PREFIX}/rooms/<room_code>/flags")
    @_require_super_admin
    def admin_room_flags(room_code: str):
        body = _jbody()
        room = hub.set_room_flags(
            room_code,
            locked=body.get("locked") if "locked" in body else None,
            frozen=body.get("frozen") if "frozen" in body else None,
            description=body.get("description") if "description" in body else None,
            display_name=body.get("display_name") if "display_name" in body else None,
            client_ip=_client_ip(),
        )
        if not room:
            return _err(404, f"Room {room_code.upper()} not found.")
        admin.log_audit(
            "room.flags",
            room["code"],
            f"locked={room['locked']} frozen={room['frozen']}" + (f" name={room.get('display_name')}" if "display_name" in body else ""),
            actor_ip=_client_ip(),
        )
        return jsonify({"ok": True, "room": room})

    @app.post(f"{ADMIN_API_PREFIX}/rooms/<room_code>/clear")
    @_require_super_admin
    def admin_room_clear(room_code: str):
        code = room_code.strip().upper()
        hub.clear_messages(code, is_admin=True)
        admin.log_audit("room.clear_chat", code, "Cleared room chat history", actor_ip=_client_ip())
        return jsonify({"ok": True, "room": code})

    @app.delete(f"{ADMIN_API_PREFIX}/rooms/<room_code>")
    @_require_super_admin
    def admin_delete_room(room_code: str):
        res = hub.delete_room(room_code, admin_mgr=admin)
        if not res:
            return _err(404, f"Room {room_code.upper()} not found.")
        admin.log_audit(
            "room.delete",
            res["code"],
            f"Removed {res['removed_peers']} peer(s) and {res['removed_files']} file(s)",
            actor_ip=_client_ip(),
        )
        return jsonify({"ok": True, **res})

    @app.delete(f"{ADMIN_API_PREFIX}/rooms/<room_code>/messages/<msg_id>")
    @_require_super_admin
    def admin_delete_message(room_code: str, msg_id: str):
        code = room_code.strip().upper()
        if not hub.delete_message(code, msg_id, is_admin=True):
            return _err(404, "Message not found.")
        admin.log_audit("message.delete", f"{code}/{msg_id}", "Deleted message", actor_ip=_client_ip())
        return jsonify({"ok": True})

    @app.post(f"{ADMIN_API_PREFIX}/broadcast")
    @_require_super_admin
    def admin_broadcast():
        body = _jbody()
        text = str(body.get("text") or "").strip()
        room_code = str(body.get("room") or "").strip().upper()
        if not text:
            return _err(400, "Broadcast text cannot be empty.")
        rooms = hub.broadcast_admin_message(text, room_code=room_code)
        admin.log_audit(
            "room.broadcast",
            room_code or "ALL_ROOMS",
            f"Delivered to {len(rooms)} room(s): {text[:80]}",
            actor_ip=_client_ip(),
        )
        return jsonify({"ok": True, "delivered_rooms": rooms})

    @app.get(f"{ADMIN_API_PREFIX}/users")
    @_require_super_admin
    def admin_list_users():
        return jsonify({"ok": True, "users": hub.list_all_users(admin_mgr=admin)})

    @app.post(f"{ADMIN_API_PREFIX}/users/kick")
    @_require_super_admin
    def admin_kick_user():
        body = _jbody()
        room = str(body.get("room") or "").strip().upper()
        cid = str(body.get("client_id") or "").strip()
        reason = str(body.get("reason") or "Kicked by Super Admin").strip()
        if not hub.kick_peer(room, cid, reason=reason, admin_mgr=admin):
            return _err(404, "User not found in that room.")
        admin.log_audit("user.kick", f"{room}/{cid}", reason, actor_ip=_client_ip())
        return jsonify({"ok": True})

    @app.post(f"{ADMIN_API_PREFIX}/users/mute")
    @_require_super_admin
    def admin_mute_user():
        body = _jbody()
        cid = str(body.get("client_id") or "").strip()
        muted = bool(body.get("muted", True))
        reason = str(body.get("reason") or "").strip()
        if not cid:
            return _err(400, "client_id is required.")
        admin.set_muted(cid, muted, reason=reason, actor_ip=_client_ip())
        return jsonify({"ok": True, "client_id": cid, "muted": muted})

    @app.post(f"{ADMIN_API_PREFIX}/users/role")
    @_require_super_admin
    def admin_user_role():
        body = _jbody()
        room = str(body.get("room") or "").strip().upper()
        cid = str(body.get("client_id") or "").strip()
        new_role = str(body.get("role") or "user").strip()
        if new_role not in ("user", "moderator"):
            return _err(400, "Role must be 'user' or 'moderator'.")
        if not hub.set_peer_role(room, cid, new_role):
            return _err(404, "User not found in that room.")
        admin.log_audit("user.role", f"{room}/{cid}", f"role={new_role}", actor_ip=_client_ip())
        return jsonify({"ok": True, "room": room, "client_id": cid, "role": new_role})

    @app.get(f"{ADMIN_API_PREFIX}/bans")
    @_require_super_admin
    def admin_list_bans():
        return jsonify({"ok": True, "bans": admin.list_bans()})

    @app.post(f"{ADMIN_API_PREFIX}/bans")
    @_require_super_admin
    def admin_add_ban():
        body = _jbody()
        ttype = str(body.get("type") or "cid").strip().lower()
        tval = str(body.get("value") or "").strip()
        reason = str(body.get("reason") or "Banned by Super Admin").strip()
        duration = _safe_int(body.get("duration_minutes"), 0)
        if not tval:
            return _err(400, "Ban target value is required.")
        try:
            entry = admin.add_ban(ttype, tval, reason=reason, duration_minutes=duration, actor_ip=_client_ip())
        except ValueError as exc:
            return _err(400, str(exc))
        kicked = hub.kick_everywhere(
            client_id=tval if entry["type"] == "cid" else "",
            client_ip=tval if entry["type"] == "ip" else "",
            reason=f"Banned: {entry['reason']}",
            admin_mgr=admin,
        )
        return jsonify({"ok": True, "ban": entry, "kicked_sessions": kicked})

    @app.delete(f"{ADMIN_API_PREFIX}/bans/<path:ban_key>")
    @_require_super_admin
    def admin_remove_ban(ban_key: str):
        if not admin.remove_ban(ban_key, actor_ip=_client_ip()):
            return _err(404, "Ban record not found.")
        return jsonify({"ok": True})

    @app.get(f"{ADMIN_API_PREFIX}/files")
    @_require_super_admin
    def admin_list_files():
        return jsonify({"ok": True, "files": hub.list_all_files(admin_mgr=admin)})

    @app.delete(f"{ADMIN_API_PREFIX}/files/<file_id>")
    @_require_super_admin
    def admin_delete_file(file_id: str):
        res = hub.delete_file(file_id)
        if not res:
            return _err(404, "File not found.")
        admin.log_audit(
            "file.delete",
            f"{res['room']}/{res['filename']}",
            f"Freed {res['freed_bytes']} bytes",
            actor_ip=_client_ip(),
        )
        return jsonify({"ok": True, **res})

    @app.post(f"{ADMIN_API_PREFIX}/storage/purge")
    @_require_super_admin
    def admin_purge_storage():
        body = _jbody()
        room = str(body.get("room") or "").strip().upper()
        expired_only = bool(body.get("expired_only", False))
        res = hub.purge_files(room_code=room, expired_only=expired_only, admin_mgr=admin)
        admin.log_audit(
            "storage.purge",
            room or ("EXPIRED" if expired_only else "ALL_FILES"),
            f"Removed {res['removed_files']} file(s), freed {res['freed_bytes']} bytes",
            actor_ip=_client_ip(),
        )
        return jsonify({"ok": True, **res})

    @app.get(f"{ADMIN_API_PREFIX}/groups")
    @_require_super_admin
    def admin_list_groups():
        return jsonify({"ok": True, "groups": hub.list_all_groups(admin_mgr=admin)})

    @app.delete(f"{ADMIN_API_PREFIX}/groups/<room_code>/<group_id>")
    @_require_super_admin
    def admin_delete_group(room_code: str, group_id: str):
        try:
            res = hub.delete_group(room_code, group_id, actor_id="SUPER_ADMIN", is_super_admin=True)
        except KeyError as exc:
            return _err(404, str(exc))
        admin.log_audit(
            "group.delete",
            f"{res['room']}/{res['name']} ({group_id})",
            f"Removed group and {res['removed_files']} file(s)",
            actor_ip=_client_ip(),
        )
        return jsonify(res)

    @app.get(f"{ADMIN_API_PREFIX}/audit")
    @_require_super_admin
    def admin_get_audit():
        limit = _safe_int(request.args.get("limit"), 100)
        q = request.args.get("q", "")
        return jsonify({"ok": True, "entries": admin.get_audit(limit=limit, query=q)})

    @app.post(f"{ADMIN_API_PREFIX}/audit/clear")
    @_require_super_admin
    def admin_clear_audit():
        admin.clear_audit(actor_ip=_client_ip())
        return jsonify({"ok": True})

    # ------------------------------------------------------------------
    # High-Speed In-Memory Cloud Room Endpoints (Vercel + Mobile Web)
    # ------------------------------------------------------------------

    @app.post("/api/cloud/join")
    def cloud_join():
        body = _jbody()
        req_room = str(body.get("room") or "").strip().upper()
        pub_ip = _client_ip()
        det_wifi = hub.resolve_wifi_room(pub_ip) if pub_ip else ""
        auto_detected = False
        if not req_room:
            org_room = str(admin.get_policies().get("default_org_room") or "").strip().upper()
            if org_room:
                req_room = org_room
            elif det_wifi:
                req_room = det_wifi
                auto_detected = True
        try:
            res = hub.join_room(
                room_code=req_room,
                client_id=sanitize_client_id(body.get("client_id") or ""),
                display_name=str(body.get("display_name") or "Device"),
                device_type=str(body.get("device_type") or "desktop"),
                client_ip=pub_ip,
                pub_key_jwk=body.get("pub_key_jwk") if isinstance(body.get("pub_key_jwk"), dict) else None,
                key_fingerprint=str(body.get("key_fingerprint") or ""),
                avatar_url=body.get("avatar_url") if "avatar_url" in body else None,
                about=body.get("about") if "about" in body else None,
                admin_mgr=admin,
                is_admin=bool(_current_admin()),
            )
            res["detected_wifi_room"] = det_wifi
            res["detected_wifi_display_name"] = hub.get_room_display_name(det_wifi) if det_wifi else ""
            res["client_ip"] = pub_ip
            res["auto_detected"] = auto_detected
            return jsonify(res)
        except PolicyError as exc:
            return _err(exc.status_code, str(exc))

    @app.get("/api/cloud/rooms/available")
    def cloud_rooms_available():
        cur_room = request.args.get("room", "").strip().upper()
        pub_ip = _client_ip()
        det_wifi = hub.resolve_wifi_room(pub_ip) if pub_ip else ""
        pol = admin.public_policies()
        rooms = hub.list_available_rooms(current_room=cur_room, detected_room=det_wifi, admin_mgr=admin)
        return jsonify({
            "ok": True,
            "current_room": cur_room,
            "detected_wifi_room": det_wifi,
            "detected_wifi_display_name": hub.get_room_display_name(det_wifi) if det_wifi else "",
            "client_ip": pub_ip,
            "default_org_room": pol.get("default_org_room", ""),
            "default_org_name": pol.get("default_org_name", ""),
            "rooms": rooms,
        })

    @app.post("/api/cloud/keys")
    def cloud_update_keys():
        body = _jbody()
        room = str(body.get("room") or "").strip().upper()
        cid = str(body.get("client_id") or "").strip()
        pub_key_jwk = body.get("pub_key_jwk")
        fp = str(body.get("key_fingerprint") or "")
        if not room or not cid or not isinstance(pub_key_jwk, dict):
            return _err(400, "room, client_id, and pub_key_jwk are required.")
        hub.update_peer_key(room, cid, pub_key_jwk, fp)
        return jsonify({"ok": True})

    @app.post("/api/cloud/room/name")
    def cloud_room_display_name():
        body = _jbody()
        room = str(body.get("room") or "").strip().upper()
        name = str(body.get("display_name") or "").strip()[:48]
        if not room:
            return _err(400, "Room code is required.")
        saved = hub.set_room_display_name(room, name, client_ip=_client_ip())
        return jsonify({"ok": True, "room": room, "room_display_name": saved})

    @app.post("/api/cloud/profile")
    def cloud_profile():
        body = _jbody()
        room = str(body.get("room") or "").strip().upper()
        cid = str(body.get("client_id") or "").strip()
        name = str(body.get("display_name") or "").strip()[:40]
        if not room or not cid:
            return _err(400, "Room code and client id are required.")
        if not name:
            return _err(400, "Display name cannot be empty.")
        has_avatar = "avatar_url" in body
        avatar_val = sanitize_avatar_url(body.get("avatar_url")) if has_avatar else None
        has_about = "about" in body
        about_val = (str(body.get("about") or "").strip()[:140] or "Available on LANShare") if has_about else None
        hub.rename_peer(room, cid, name, avatar_url=avatar_val, about=about_val, client_ip=_client_ip(), admin_mgr=admin)
        return jsonify({
            "ok": True,
            "display_name": name,
            **({"avatar_url": avatar_val} if has_avatar else {}),
            **({"about": about_val} if has_about else {}),
        })

    @app.get("/api/cloud/status")
    def cloud_status():
        room = request.args.get("room", "").strip().upper()
        cid = request.args.get("client_id", "").strip()
        dname = request.args.get("display_name", "").strip()
        dtype = request.args.get("device_type", "").strip()
        if not room:
            return _err(400, "Room code is required.")
        hb = {"ok": True}
        if cid:
            hb = hub.heartbeat(room, cid, dname, dtype, client_ip=_client_ip(), admin_mgr=admin)
            if not hb.get("ok"):
                return jsonify({
                    "ok": False,
                    "cloud_mode": True,
                    "room": room,
                    "banned": bool(hb.get("banned")),
                    "kicked": bool(hb.get("kicked")),
                    "locked": bool(hb.get("locked")),
                    "room_closed": bool(hb.get("room_closed")),
                    "reason": hb.get("reason", "Access denied"),
                    "policies": admin.public_policies(),
                    "peers": [],
                    "messages": [],
                    "dm_messages": [],
                    "groups": [],
                    "rtc_signals": [],
                }), 403
        pub_ip = _client_ip()
        det_wifi = hub.resolve_wifi_room(pub_ip) if pub_ip else ""
        state = hub.get_room_state(room, cid, admin_mgr=admin)
        state["cloud_mode"] = True
        state["ui_version"] = ui_version
        state["policies"] = admin.public_policies()
        state["detected_wifi_room"] = det_wifi
        state["detected_wifi_display_name"] = (
            state.get("room_display_name", "")
            if det_wifi == room
            else (hub.get_room_display_name(det_wifi) if det_wifi else "")
        )
        state["client_ip"] = pub_ip
        state["rtc_signals"] = hub.pop_rtc_signals(room, cid) if cid else []
        return jsonify(state)

    @app.post("/api/cloud/chat/send")
    def cloud_chat_send():
        body = _jbody()
        room = str(body.get("room") or "").strip().upper()
        cid = str(body.get("client_id") or "").strip()
        sname = str(body.get("sender_name") or "Device").strip()
        text = str(body.get("text") or "").strip()
        voice = _clean_voice_b64(body.get("voice_b64") or "")
        recipient_id = sanitize_client_id(body.get("recipient_id") or "")
        group_id = str(body.get("group_id") or "").strip()
        e2ee = body.get("e2ee") if isinstance(body.get("e2ee"), dict) else None
        has_ct = bool(e2ee and e2ee.get("ct"))
        if not room:
            return _err(400, "Room code is required.")
        if not text and not voice and not has_ct:
            return _err(400, "Message text, voice note, or encrypted payload cannot be empty.")
        if len(voice) > 4_000_000 or (has_ct and len(str(e2ee.get("ct", ""))) > 5_500_000):
            return _err(400, "Message payload is too large.")
        kind = str(body.get("kind") or "text")
        if kind not in ("text", "call", "voice", "meet"):
            kind = "text"
        extra_meta = None
        if kind == "call":
            extra_meta = {"call_mode": str(body.get("call_mode") or "video")}
        elif kind == "meet":
            extra_meta = {
                "meet_code": re.sub(r"[^A-Za-z0-9\-]", "", str(body.get("meet_code") or "").strip().upper())[:16],
                "meet_title": str(body.get("meet_title") or "Group Meeting").strip()[:80],
            }
        try:
            entry = hub.add_message(
                room_code=room,
                sender_id=sanitize_client_id(cid),
                sender_name=sname,
                text=text,
                voice_b64=voice,
                voice_mime=str(body.get("voice_mime") or "audio/webm"),
                voice_sec=_safe_float(body.get("voice_sec"), 0.0),
                reply_to=_clean_reply_to(body.get("reply_to")),
                kind=kind,
                file_meta=extra_meta,
                recipient_id=recipient_id,
                group_id=group_id,
                e2ee=e2ee if has_ct else None,
                client_ip=_client_ip(),
                admin_mgr=admin,
                is_admin=bool(_current_admin()),
            )
            return jsonify({"ok": True, "message": entry})
        except PolicyError as exc:
            return _err(exc.status_code, str(exc))

    @app.post("/api/cloud/chat/edit")
    def cloud_chat_edit():
        body = _jbody()
        room = str(body.get("room") or "").strip().upper()
        mid = str(body.get("id") or "").strip()
        text = str(body.get("text") or "").strip()
        e2ee = body.get("e2ee") if isinstance(body.get("e2ee"), dict) else None
        if not text and not (e2ee and e2ee.get("ct")):
            return _err(400, "Edited message cannot be empty.")
        try:
            ok = hub.edit_message(
                room,
                mid,
                new_text=text,
                e2ee=e2ee,
                sender_id=str(body.get("client_id") or "").strip(),
                recipient_id=str(body.get("recipient_id") or "").strip(),
                group_id=str(body.get("group_id") or "").strip(),
            )
        except PolicyError as exc:
            return _err(exc.status_code, str(exc))
        if not ok:
            return _err(404, "Message not found.")
        return jsonify({"ok": True})

    @app.post("/api/cloud/chat/delete")
    def cloud_chat_delete():
        body = _jbody()
        room = str(body.get("room") or "").strip().upper()
        mid = str(body.get("id") or "").strip()
        ok = hub.delete_message(
            room,
            mid,
            sender_id=str(body.get("client_id") or "").strip(),
            recipient_id=str(body.get("recipient_id") or "").strip(),
            group_id=str(body.get("group_id") or "").strip(),
            is_admin=bool(_current_admin()),
        )
        if not ok:
            return _err(404, "Message not found.")
        return jsonify({"ok": True})

    @app.post("/api/cloud/chat/clear")
    def cloud_chat_clear():
        body = _jbody()
        room = str(body.get("room") or "").strip().upper()
        if room:
            hub.clear_messages(
                room,
                sender_id=str(body.get("client_id") or "").strip(),
                recipient_id=str(body.get("recipient_id") or "").strip(),
                group_id=str(body.get("group_id") or "").strip(),
                is_admin=bool(_current_admin()),
            )
        return jsonify({"ok": True})

    @app.post("/api/cloud/chat/seen")
    def cloud_chat_seen():
        body = _jbody()
        room = str(body.get("room") or "").strip().upper()
        cid = str(body.get("client_id") or "").strip()
        if not room or not cid:
            return jsonify({"ok": True, "marked": 0})
        marked = hub.mark_messages_seen(
            room_code=room,
            client_id=cid,
            recipient_id=str(body.get("recipient_id") or "").strip(),
            group_id=str(body.get("group_id") or "").strip(),
            message_ids=body.get("message_ids") if isinstance(body.get("message_ids"), list) else None,
        )
        return jsonify({"ok": True, "marked": marked})

    @app.post("/api/cloud/chat/played")
    def cloud_chat_played():
        body = _jbody()
        room = str(body.get("room") or "").strip().upper()
        cid = str(body.get("client_id") or "").strip()
        if not room or not cid:
            return jsonify({"ok": True, "marked": 0})
        marked = hub.mark_messages_played(
            room_code=room,
            client_id=cid,
            recipient_id=str(body.get("recipient_id") or "").strip(),
            group_id=str(body.get("group_id") or "").strip(),
            message_ids=body.get("message_ids") if isinstance(body.get("message_ids"), list) else None,
        )
        return jsonify({"ok": True, "marked": marked})

    @app.get("/api/cloud/fast-sync")
    def cloud_fast_sync():
        room = request.args.get("room", "").strip().upper()
        cid = request.args.get("client_id", "").strip()
        try:
            since_ts = float(request.args.get("since", "0") or 0.0)
        except ValueError:
            since_ts = 0.0
        return jsonify(hub.fast_sync(room, cid, since_ts=since_ts))

    # --- WhatsApp-Style Cloud Group Endpoints ---

    @app.post("/api/cloud/groups/create")
    def cloud_group_create():
        body = _jbody()
        room = str(body.get("room") or "").strip().upper()
        cid = str(body.get("client_id") or "").strip()
        cname = str(body.get("creator_name") or "Device").strip()
        name = str(body.get("name") or "").strip()
        if not room or not cid:
            return _err(400, "room and client_id are required.")
        try:
            grp = hub.create_group(
                room_code=room,
                creator_id=cid,
                creator_name=cname,
                name=name,
                member_ids=body.get("member_ids") or [],
                member_keys=body.get("member_keys") if isinstance(body.get("member_keys"), dict) else None,
                description=str(body.get("description") or ""),
                only_admins_send=bool(body.get("only_admins_send", False)),
                client_ip=_client_ip(),
                admin_mgr=admin,
                is_admin=bool(_current_admin()),
            )
            return jsonify({"ok": True, "group": grp})
        except PolicyError as exc:
            return _err(exc.status_code, str(exc))
        except ValueError as exc:
            return _err(400, str(exc))

    @app.post("/api/cloud/groups/<group_id>/members/add")
    def cloud_group_add_members(group_id: str):
        body = _jbody()
        room = str(body.get("room") or "").strip().upper()
        cid = str(body.get("client_id") or "").strip()
        try:
            grp = hub.add_group_members(
                room_code=room,
                group_id=group_id,
                actor_id=cid,
                member_ids=body.get("member_ids") or [],
                member_keys=body.get("member_keys") if isinstance(body.get("member_keys"), dict) else None,
                is_super_admin=bool(_current_admin()),
            )
            return jsonify({"ok": True, "group": grp})
        except PolicyError as exc:
            return _err(exc.status_code, str(exc))
        except KeyError as exc:
            return _err(404, str(exc))

    @app.post("/api/cloud/groups/<group_id>/members/remove")
    def cloud_group_remove_member(group_id: str):
        body = _jbody()
        room = str(body.get("room") or "").strip().upper()
        cid = str(body.get("client_id") or "").strip()
        target_id = str(body.get("target_id") or "").strip()
        try:
            grp = hub.remove_group_member(
                room_code=room,
                group_id=group_id,
                actor_id=cid,
                target_id=target_id,
                rotated_member_keys=body.get("member_keys") if isinstance(body.get("member_keys"), dict) else None,
                is_super_admin=bool(_current_admin()),
            )
            return jsonify({"ok": True, "group": grp})
        except PolicyError as exc:
            return _err(exc.status_code, str(exc))
        except KeyError as exc:
            return _err(404, str(exc))
        except ValueError as exc:
            return _err(400, str(exc))

    @app.post("/api/cloud/groups/<group_id>/role")
    def cloud_group_role(group_id: str):
        body = _jbody()
        room = str(body.get("room") or "").strip().upper()
        cid = str(body.get("client_id") or "").strip()
        target_id = str(body.get("target_id") or "").strip()
        role = str(body.get("role") or "member").strip()
        try:
            grp = hub.set_group_member_role(
                room_code=room,
                group_id=group_id,
                actor_id=cid,
                target_id=target_id,
                role=role,
                is_super_admin=bool(_current_admin()),
            )
            return jsonify({"ok": True, "group": grp})
        except PolicyError as exc:
            return _err(exc.status_code, str(exc))
        except KeyError as exc:
            return _err(404, str(exc))
        except ValueError as exc:
            return _err(400, str(exc))

    @app.post("/api/cloud/groups/<group_id>/settings")
    def cloud_group_settings(group_id: str):
        body = _jbody()
        room = str(body.get("room") or "").strip().upper()
        cid = str(body.get("client_id") or "").strip()
        try:
            grp = hub.update_group_settings(
                room_code=room,
                group_id=group_id,
                actor_id=cid,
                name=body.get("name") if "name" in body else None,
                description=body.get("description") if "description" in body else None,
                only_admins_send=body.get("only_admins_send") if "only_admins_send" in body else None,
                is_super_admin=bool(_current_admin()),
            )
            return jsonify({"ok": True, "group": grp})
        except PolicyError as exc:
            return _err(exc.status_code, str(exc))
        except KeyError as exc:
            return _err(404, str(exc))
        except ValueError as exc:
            return _err(400, str(exc))

    @app.post("/api/cloud/groups/<group_id>/keys/rotate")
    def cloud_group_rotate_keys(group_id: str):
        body = _jbody()
        room = str(body.get("room") or "").strip().upper()
        cid = str(body.get("client_id") or "").strip()
        try:
            grp = hub.rotate_group_keys(
                room_code=room,
                group_id=group_id,
                actor_id=cid,
                member_keys=body.get("member_keys") if isinstance(body.get("member_keys"), dict) else {},
                is_super_admin=bool(_current_admin()),
            )
            return jsonify({"ok": True, "group": grp})
        except PolicyError as exc:
            return _err(exc.status_code, str(exc))
        except KeyError as exc:
            return _err(404, str(exc))
        except ValueError as exc:
            return _err(400, str(exc))

    @app.post("/api/cloud/groups/<group_id>/leave")
    def cloud_group_leave(group_id: str):
        body = _jbody()
        room = str(body.get("room") or "").strip().upper()
        cid = str(body.get("client_id") or "").strip()
        try:
            res = hub.leave_group(room, group_id, cid)
            return jsonify(res)
        except KeyError as exc:
            return _err(404, str(exc))

    @app.route("/api/cloud/groups/<group_id>", methods=["DELETE"])
    @app.route("/api/cloud/groups/<group_id>/delete", methods=["POST", "DELETE"])
    def cloud_group_delete(group_id: str):
        body = _jbody()
        room = str(body.get("room") or request.args.get("room") or "").strip().upper()
        cid = str(body.get("client_id") or request.args.get("client_id") or "").strip()
        try:
            res = hub.delete_group(room, group_id, actor_id=cid, is_super_admin=bool(_current_admin()))
            return jsonify(res)
        except PolicyError as exc:
            return _err(exc.status_code, str(exc))
        except KeyError as exc:
            return _err(404, str(exc))

    @app.post("/api/cloud/upload/init")
    def cloud_upload_init():
        body = _jbody()
        room = str(body.get("room") or "").strip().upper()
        if not room:
            return _err(400, "Room code is required.")
        try:
            res = hub.init_file(
                room_code=room,
                filename=str(body.get("filename") or "file.bin"),
                size_bytes=int(body.get("size_bytes") or 0),
                total_chunks=int(body.get("total_chunks") or 1),
                sender_id=str(body.get("client_id") or ""),
                sender_name=str(body.get("sender_name") or "Device"),
                mime=str(body.get("mime") or "application/octet-stream"),
                recipient_id=str(body.get("recipient_id") or ""),
                group_id=str(body.get("group_id") or ""),
                e2ee_file=bool(body.get("e2ee_file", False)),
                e2ee=body.get("e2ee") if isinstance(body.get("e2ee"), dict) else None,
                client_ip=_client_ip(),
                admin_mgr=admin,
                is_admin=bool(_current_admin()),
            )
            return jsonify(res)
        except PolicyError as exc:
            return _err(exc.status_code, str(exc))
        except ValueError as exc:
            return _err(400, str(exc))

    @app.post("/api/cloud/upload/chunk/<file_id>/<int:chunk_idx>")
    def cloud_upload_chunk(file_id: str, chunk_idx: int):
        data = request.get_data(cache=False)
        try:
            res = hub.put_chunk(file_id, chunk_idx, data, admin_mgr=admin)
            return jsonify(res)
        except KeyError as exc:
            return _err(404, str(exc))
        except ValueError as exc:
            return _err(400, str(exc))

    @app.post("/api/cloud/upload/complete/<file_id>")
    def cloud_upload_complete(file_id: str):
        body = _jbody()
        reply_to = body.get("reply_to") if isinstance(body.get("reply_to"), dict) else None
        e2ee = body.get("e2ee") if isinstance(body.get("e2ee"), dict) else None
        caption = str(body.get("caption") or "").strip()[:500]
        try:
            res = hub.finalize_file(file_id, reply_to=reply_to, e2ee=e2ee, caption=caption, admin_mgr=admin, is_admin=bool(_current_admin()))
            return jsonify(res)
        except KeyError as exc:
            return _err(404, str(exc))
        except ValueError as exc:
            return _err(400, str(exc))

    @app.post("/api/cloud/upload/direct")
    def cloud_upload_direct():
        if "file" not in request.files:
            return _err(400, "No file uploaded.")
        up = request.files["file"]
        room = str(request.form.get("room") or "").strip().upper()
        if not room:
            return _err(400, "Room code is required.")
        data = up.read()
        e2ee_raw = request.form.get("e2ee") or ""
        e2ee_obj = None
        if e2ee_raw:
            try:
                parsed = json.loads(e2ee_raw)
                if isinstance(parsed, dict):
                    e2ee_obj = parsed
            except json.JSONDecodeError:
                pass
        is_enc_file = str(request.form.get("e2ee_file") or "") in ("1", "true", "yes")
        guessed_mime = up.mimetype or "application/octet-stream"
        if not is_enc_file and guessed_mime == "application/octet-stream":
            guessed_mime = mimetypes.guess_type(up.filename or "")[0] or guessed_mime
        try:
            res = hub.add_direct_file(
                room_code=room,
                filename=up.filename or "file.bin",
                data=data,
                sender_id=str(request.form.get("client_id") or ""),
                sender_name=str(request.form.get("sender_name") or "Device"),
                mime=guessed_mime,
                caption=str(request.form.get("caption") or ""),
                recipient_id=str(request.form.get("recipient_id") or ""),
                group_id=str(request.form.get("group_id") or ""),
                e2ee_file=is_enc_file,
                e2ee=e2ee_obj,
                client_ip=_client_ip(),
                admin_mgr=admin,
                is_admin=bool(_current_admin()),
            )
            return jsonify(res)
        except PolicyError as exc:
            return _err(exc.status_code, str(exc))
        except ValueError as exc:
            return _err(400, str(exc))

    @app.get("/api/cloud/download/<file_id>/info")
    def cloud_download_info(file_id: str):
        meta = hub.get_file_meta(file_id)
        if not meta:
            return _err(404, "File expired or not found.")
        return jsonify({
            "ok": True,
            "file_id": file_id,
            "filename": meta.get("filename", "file.bin"),
            "mime": meta.get("mime", "application/octet-stream"),
            "size_bytes": int(meta.get("stored_bytes") or meta.get("size_bytes") or 0),
            "total_chunks": int(meta.get("total_chunks") or 1),
            "e2ee_file": bool(meta.get("e2ee_file", False)),
        })

    @app.get("/api/cloud/download/<file_id>/chunk/<int:chunk_idx>")
    def cloud_download_chunk(file_id: str, chunk_idx: int):
        data = hub.get_file_chunk(file_id, chunk_idx)
        if data is None:
            return _err(404, "Chunk expired or not found.")
        return Response(
            data,
            mimetype="application/octet-stream",
            headers={
                "Content-Length": str(len(data)),
                "Cache-Control": "private, max-age=300",
            },
        )

    @app.get("/api/cloud/download/<file_id>")
    def cloud_download(file_id: str):
        f = hub.get_file(file_id)
        if not f:
            return _err(404, "File expired or not found.")

        def _stream():
            for idx in range(f["total_chunks"]):
                chunk = f["chunks"].get(idx, b"")
                if chunk:
                    yield chunk

        fname = f["filename"].replace('"', "").replace("\r", "").replace("\n", "")
        inline = request.args.get("inline") == "1"
        mime = f.get("mime") or "application/octet-stream"
        if not f.get("e2ee_file") and mime == "application/octet-stream":
            mime = mimetypes.guess_type(fname)[0] or mime
        disp = "inline" if inline else "attachment"
        return Response(
            _stream(),
            mimetype=mime,
            headers={
                "Content-Disposition": f'{disp}; filename="{fname}"',
                "Content-Length": str(f["stored_bytes"]),
                "Cache-Control": "private, max-age=300",
            },
        )

    @app.post("/api/rtc/signal")
    def rtc_signal_post():
        body = _jbody()
        room = str(body.get("room") or "LOCAL").strip().upper()
        from_id = str(body.get("from_id") or "").strip()
        from_name = str(body.get("from_name") or profile_state["display_name"]).strip()
        to_id = str(body.get("to_id") or "*").strip()
        sig_type = str(body.get("type") or "").strip()
        if not from_id or not sig_type:
            return _err(400, "from_id and type are required.")
        try:
            item = hub.push_rtc_signal(
                room_code=room,
                from_id=from_id,
                from_name=from_name,
                to_id=to_id,
                sig_type=sig_type,
                payload=body.get("payload"),
                admin_mgr=admin,
                is_admin=bool(_current_admin()),
            )
            return jsonify({"ok": True, "id": item["id"]})
        except PolicyError as exc:
            return _err(exc.status_code, str(exc))

    @app.get("/api/rtc/signal")
    def rtc_signal_get():
        room = request.args.get("room", "LOCAL").strip().upper()
        cid = request.args.get("client_id", "").strip()
        return jsonify({"signals": hub.pop_rtc_signals(room, cid)})

    # ------------------------------------------------------------------
    # Gmail-Linked Encrypted Chat Backup Endpoints (Neon Postgres)
    # ------------------------------------------------------------------

    @app.get("/api/cloud/backup/info")
    def cloud_backup_info():
        email = request.args.get("email", "").strip()
        try:
            return jsonify(hub.get_chat_backup_info(email))
        except ValueError as exc:
            return _err(400, str(exc))

    @app.post("/api/cloud/backup/save")
    def cloud_backup_save():
        body = _jbody()
        try:
            res = hub.save_chat_backup(
                email=str(body.get("email") or ""),
                backup_pin=str(body.get("backup_pin") or ""),
                payload_enc=body.get("payload_enc") if isinstance(body.get("payload_enc"), dict) else {},
                meta=body.get("meta") if isinstance(body.get("meta"), dict) else {},
                client_ip=_client_ip(),
                force_overwrite=bool(body.get("force_overwrite", False)),
            )
            return jsonify(res)
        except PolicyError as exc:
            return _err(exc.status_code, str(exc))
        except ValueError as exc:
            return _err(400, str(exc))

    @app.post("/api/cloud/backup/restore")
    def cloud_backup_restore():
        body = _jbody()
        try:
            res = hub.restore_chat_backup(
                email=str(body.get("email") or ""),
                backup_pin=str(body.get("backup_pin") or ""),
                client_ip=_client_ip(),
            )
            return jsonify(res)
        except KeyError as exc:
            return _err(404, str(exc))
        except PolicyError as exc:
            return _err(exc.status_code, str(exc))
        except ValueError as exc:
            return _err(400, str(exc))

    @app.post("/api/cloud/backup/delete")
    def cloud_backup_delete():
        body = _jbody()
        try:
            res = hub.delete_chat_backup(
                email=str(body.get("email") or ""),
                backup_pin=str(body.get("backup_pin") or ""),
                client_ip=_client_ip(),
            )
            return jsonify(res)
        except KeyError as exc:
            return _err(404, str(exc))
        except PolicyError as exc:
            return _err(exc.status_code, str(exc))
        except ValueError as exc:
            return _err(400, str(exc))

    # ------------------------------------------------------------------
    # WhatsApp-Style 24-Hour Status Endpoints (Strict Audience Privacy)
    # ------------------------------------------------------------------

    @app.get("/api/cloud/statuses")
    def cloud_statuses_list():
        room = request.args.get("room", "").strip().upper()
        cid = request.args.get("client_id", "").strip()
        if not room or not cid:
            return _err(400, "room and client_id are required.")
        return jsonify({"ok": True, "statuses": hub.list_statuses_for_viewer(room, cid)})

    @app.post("/api/cloud/statuses")
    def cloud_statuses_create():
        body = _jbody()
        try:
            st = hub.create_status(
                room_code=str(body.get("room") or ""),
                owner_id=str(body.get("client_id") or ""),
                owner_name=str(body.get("display_name") or "Device"),
                owner_avatar=str(body.get("avatar_url") or ""),
                kind=str(body.get("kind") or "text"),
                text=str(body.get("text") or ""),
                media_url=str(body.get("media_url") or ""),
                media_mime=str(body.get("media_mime") or ""),
                media_dur=_safe_float(body.get("media_dur"), 0.0),
                media_file_id=str(body.get("media_file_id") or ""),
                bg_color=str(body.get("bg_color") or "#008069"),
                privacy_mode=str(body.get("privacy_mode") or "all"),
                allowed_ids=body.get("allowed_ids") if isinstance(body.get("allowed_ids"), list) else [],
                excluded_ids=body.get("excluded_ids") if isinstance(body.get("excluded_ids"), list) else [],
                client_ip=_client_ip(),
                admin_mgr=admin,
                is_admin=bool(_current_admin()),
            )
            return jsonify({"ok": True, "status": st})
        except PolicyError as exc:
            return _err(exc.status_code, str(exc))
        except ValueError as exc:
            return _err(400, str(exc))

    @app.post("/api/cloud/statuses/<status_id>/view")
    def cloud_statuses_view(status_id: str):
        body = _jbody()
        try:
            res = hub.mark_status_viewed(
                room_code=str(body.get("room") or ""),
                status_id=status_id,
                viewer_id=str(body.get("client_id") or ""),
                viewer_name=str(body.get("display_name") or ""),
                viewer_avatar=str(body.get("avatar_url") or ""),
            )
            return jsonify(res)
        except KeyError as exc:
            return _err(404, str(exc))
        except PolicyError as exc:
            return _err(exc.status_code, str(exc))
        except ValueError as exc:
            return _err(400, str(exc))

    @app.delete("/api/cloud/statuses/<status_id>")
    def cloud_statuses_delete(status_id: str):
        body = _jbody()
        room = str(body.get("room") or request.args.get("room") or "").strip().upper()
        cid = str(body.get("client_id") or request.args.get("client_id") or "").strip()
        try:
            ok = hub.delete_status(room, status_id, actor_id=cid, is_super_admin=bool(_current_admin()))
        except PolicyError as exc:
            return _err(exc.status_code, str(exc))
        if not ok:
            return _err(404, "Status not found.")
        return jsonify({"ok": True, "deleted": status_id})

    @app.post("/api/cloud/statuses/media/direct")
    def cloud_status_media_direct():
        if "file" not in request.files:
            return _err(400, "No status media file uploaded.")
        up = request.files["file"]
        room = str(request.form.get("room") or "").strip().upper()
        cid = str(request.form.get("client_id") or "").strip()
        if not room or not cid:
            return _err(400, "room and client_id are required.")
        data = up.read()
        mime = up.mimetype or mimetypes.guess_type(up.filename or "")[0] or "video/mp4"
        try:
            res = hub.store_status_media_direct(
                room_code=room,
                filename=up.filename or "status.mp4",
                data=data,
                sender_id=cid,
                mime=mime,
                client_ip=_client_ip(),
                admin_mgr=admin,
                is_admin=bool(_current_admin()),
            )
            return jsonify(res)
        except PolicyError as exc:
            return _err(exc.status_code, str(exc))
        except ValueError as exc:
            return _err(400, str(exc))

    @app.post("/api/cloud/statuses/media/init")
    def cloud_status_media_init():
        body = _jbody()
        try:
            res = hub.init_status_media(
                room_code=str(body.get("room") or ""),
                filename=str(body.get("filename") or "status.mp4"),
                size_bytes=int(body.get("size_bytes") or 0),
                total_chunks=int(body.get("total_chunks") or 1),
                sender_id=str(body.get("client_id") or ""),
                mime=str(body.get("mime") or "video/mp4"),
                client_ip=_client_ip(),
                admin_mgr=admin,
                is_admin=bool(_current_admin()),
            )
            return jsonify(res)
        except PolicyError as exc:
            return _err(exc.status_code, str(exc))
        except ValueError as exc:
            return _err(400, str(exc))

    @app.post("/api/cloud/statuses/media/complete/<file_id>")
    def cloud_status_media_complete(file_id: str):
        try:
            res = hub.finalize_status_media(file_id)
            return jsonify(res)
        except KeyError as exc:
            return _err(404, str(exc))
        except ValueError as exc:
            return _err(400, str(exc))

    @app.get("/api/cloud/status-media/<file_id>")
    def cloud_status_media_serve(file_id: str):
        f = hub.get_file(file_id)
        if not f or not f.get("is_status_media"):
            return _err(404, "Status media expired or not found.")
        raw = b"".join(f["chunks"].get(idx, b"") for idx in range(int(f.get("total_chunks", 1))))
        total = len(raw)
        mime = f.get("mime") or mimetypes.guess_type(f.get("filename") or "")[0] or "video/mp4"
        range_hdr = request.headers.get("Range", "").strip()
        if range_hdr.startswith("bytes=") and total > 0:
            try:
                spec = range_hdr[6:].split(",")[0].strip()
                start_s, end_s = spec.split("-", 1)
                start = int(start_s) if start_s else 0
                end = int(end_s) if end_s else (total - 1)
                start = max(0, min(start, total - 1))
                end = max(start, min(end, total - 1))
                chunk = raw[start:end + 1]
                return Response(
                    chunk,
                    status=206,
                    mimetype=mime,
                    headers={
                        "Content-Range": f"bytes {start}-{end}/{total}",
                        "Accept-Ranges": "bytes",
                        "Content-Length": str(len(chunk)),
                        "Cache-Control": "private, max-age=3600",
                    },
                )
            except ValueError:
                pass
        return Response(
            raw,
            status=200,
            mimetype=mime,
            headers={
                "Accept-Ranges": "bytes",
                "Content-Length": str(total),
                "Cache-Control": "private, max-age=3600",
            },
        )

    # ------------------------------------------------------------------
    # Google Meet / Zoom-Style Open-Link Group Meetings
    # ------------------------------------------------------------------

    @app.post("/api/meet/create")
    def meet_create():
        body = _jbody()
        try:
            m = hub.create_meeting(
                host_id=str(body.get("client_id") or ""),
                host_name=str(body.get("display_name") or profile_state["display_name"]),
                title=str(body.get("title") or "Group Meeting"),
                room_code=str(body.get("room") or ""),
                group_id=str(body.get("group_id") or ""),
                avatar_url=str(body.get("avatar_url") or ""),
                admin_mgr=admin,
                is_admin=bool(_current_admin()),
            )
            # Instant ring-on-create: fan out meet_ring signals in the exact same request (0 extra RTTs)
            ring_targets = body.get("ring_targets")
            ring_room = str(body.get("room") or "").strip().upper()
            if isinstance(ring_targets, list) and ring_targets and ring_room:
                rp = body.get("ring_payload") if isinstance(body.get("ring_payload"), dict) else {}
                hub.push_rtc_signals_batch(
                    room_code=ring_room,
                    from_id=str(body.get("client_id") or m.get("host_id") or ""),
                    from_name=str(body.get("display_name") or m.get("host_name") or "Host"),
                    to_ids=[str(x) for x in ring_targets],
                    sig_type="meet_ring",
                    payload={
                        "meet_code": m["code"],
                        "meet_title": m["title"],
                        "group_id": str(body.get("group_id") or ""),
                        "group_name": str(rp.get("group_name") or m["title"]),
                        "cam": bool(rp.get("cam", True)),
                        "screen": bool(rp.get("screen", False)),
                        "join_url": str(rp.get("join_url") or f"/?meet={m['code']}"),
                    },
                )
            return jsonify({"ok": True, "meeting": m})
        except PolicyError as exc:
            return _err(exc.status_code, str(exc))

    @app.get("/api/meet/<code>")
    def meet_info(code: str):
        info = hub.get_meeting_info(code)
        if not info:
            return _err(404, "Meeting not found or has ended.")
        return jsonify({"ok": True, "meeting": info})

    @app.post("/api/meet/<code>/join")
    def meet_join(code: str):
        body = _jbody()
        try:
            res = hub.join_meeting(
                code=code,
                client_id=str(body.get("client_id") or ""),
                display_name=str(body.get("display_name") or "Guest"),
                avatar_url=str(body.get("avatar_url") or ""),
                cam_on=bool(body.get("cam_on", True)),
                mic_on=bool(body.get("mic_on", True)),
                screen_on=bool(body.get("screen_on", False)),
                admin_mgr=admin,
                is_admin=bool(_current_admin()),
            )
            return jsonify(res)
        except KeyError as exc:
            return _err(404, str(exc))
        except PolicyError as exc:
            return _err(exc.status_code, str(exc))

    @app.post("/api/meet/<code>/heartbeat")
    def meet_heartbeat(code: str):
        body = _jbody()
        res = hub.heartbeat_meeting(
            code=code,
            client_id=str(body.get("client_id") or ""),
            display_name=str(body.get("display_name") or ""),
            avatar_url=body.get("avatar_url") if "avatar_url" in body else None,
            cam_on=body.get("cam_on") if "cam_on" in body else None,
            mic_on=body.get("mic_on") if "mic_on" in body else None,
            screen_on=body.get("screen_on") if "screen_on" in body else None,
            hand_raised=body.get("hand_raised") if "hand_raised" in body else None,
        )
        return jsonify(res)

    @app.post("/api/meet/<code>/signal")
    def meet_signal(code: str):
        body = _jbody()
        from_id = str(body.get("from_id") or "").strip()
        sig_type = str(body.get("type") or "").strip()
        if not from_id or not sig_type:
            return _err(400, "from_id and type are required.")
        item = hub.push_meeting_signal(
            code=code,
            from_id=from_id,
            from_name=str(body.get("from_name") or "Guest"),
            to_id=str(body.get("to_id") or "*"),
            sig_type=sig_type,
            payload=body.get("payload"),
        )
        return jsonify({"ok": True, "id": item["id"]})

    @app.post("/api/meet/<code>/leave")
    def meet_leave(code: str):
        body = _jbody()
        res = hub.leave_meeting(
            code=code,
            client_id=str(body.get("client_id") or ""),
            end_for_all=bool(body.get("end_for_all", False)),
        )
        return jsonify(res)

    # ------------------------------------------------------------------
    # Local LAN / Desktop + Mobile Wi-Fi Endpoints
    # ------------------------------------------------------------------

    @app.get("/local/lanshare/discover")
    def discover():
        mode = request.args.get("mode", "all")
        if in_cloud:
            return jsonify({"mode": "cloud", "peers": [], "network": init_net, "warning": ""})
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
        return jsonify({"mode": mode_norm, "peers": _merged_peers_list(), "network": net, "warning": warning})

    @app.post("/local/lanshare/mode")
    def set_mode():
        guard = _require_local_host()
        if guard:
            return guard
        body = _jbody()
        mode = str(body.get("mode") or "")
        if mode not in ("lan", "wifi"):
            return _err(400, "Mode must be 'lan' or 'wifi'")
        net_cache["selected_mode"] = mode
        net_cache["user_picked"] = True
        _refresh_net(force=False)
        net = net_cache["net"]
        return jsonify({
            "selected_mode": mode,
            "network": net,
            "network_alert": _compute_alert(mode, net),
        })

    @app.get("/local/lanshare/network")
    def get_network():
        force = request.args.get("refresh", "") in ("1", "true", "yes")
        _refresh_net(force=force)
        mode = net_cache["selected_mode"]
        net = net_cache["net"]
        return jsonify({
            "selected_mode": mode,
            "wifi_ssid": _detect_windows_wifi_ssid(force=force),
            "network": net,
            "network_alert": _compute_alert(mode, net),
        })

    @app.post("/local/lanshare/network/refresh")
    def refresh_network():
        _refresh_net(force=True)
        mode = net_cache["selected_mode"]
        net = net_cache["net"]
        return jsonify({
            "selected_mode": mode,
            "wifi_ssid": _detect_windows_wifi_ssid(force=True),
            "network": net,
            "network_alert": _compute_alert(mode, net),
        })

    @app.get("/local/lanshare/wifi/available")
    def local_wifi_available():
        force = request.args.get("refresh", "") in ("1", "true", "yes")
        cur_ssid = _detect_windows_wifi_ssid(force=force)
        networks = _list_windows_wifi_networks()
        if cur_ssid and not any(n["ssid"].lower() == cur_ssid.lower() for n in networks):
            networks.insert(0, {"ssid": cur_ssid, "signal": "", "connected": True})
        else:
            for n in networks:
                n["connected"] = bool(cur_ssid and n["ssid"].lower() == cur_ssid.lower())
        return jsonify({"ok": True, "current_ssid": cur_ssid, "networks": networks})

    @app.post("/local/lanshare/test-peer")
    def test_peer():
        body = _jbody()
        ip = str(body.get("target_ip") or "").strip()
        port = int(body.get("port") or LANSHARE_TCP_PORT)
        mode = str(body.get("mode") or "lan")
        mode = mode if mode in ("lan", "wifi") else "lan"
        if not ip or not valid_ipv4(ip):
            return jsonify({
                "ok": False,
                "level": "err",
                "message": "Receiver IP is missing or invalid. Enter a valid IPv4 address (e.g. 192.168.50.1).",
                "latency_ms": None,
            })
        _refresh_net(force=False)
        net = net_cache["net"]
        m_info = net[mode]
        if not ip.startswith("127.") and not m_info["available"]:
            return jsonify({"ok": False, "level": "warn", "message": m_info["issue"], "latency_ms": None})
        t0 = time.perf_counter()
        try:
            with socket.create_connection((ip, port), timeout=2.0) as s:
                s.settimeout(2.0)
                try:
                    send_frame(s, FT_PING, b"")
                    s.recv(128)
                except OSError:
                    pass
                ms = round((time.perf_counter() - t0) * 1000.0, 1)
            return jsonify({
                "ok": True,
                "level": "ok",
                "message": f"Connected to {ip}:{port} in {ms} ms via {'Direct LAN' if mode == 'lan' else 'Same Wi-Fi'}. Ready to transfer!",
                "latency_ms": ms,
            })
        except ConnectionRefusedError:
            return jsonify({
                "ok": False,
                "level": "warn",
                "message": f"{ip} is reachable, but Receiver Mode is not started on port {port}. Click 'Start Receiver' on the target PC.",
                "latency_ms": None,
            })
        except OSError as exc:
            extra = ""
            if not ip.startswith("127.") and m_info["ip"] and not same_subnet(m_info["ip"], ip, m_info["prefix"]):
                extra = f" Your {mode.upper()} IP ({m_info['ip']}/{m_info['prefix']}) is on a different subnet from {ip}."
            return jsonify({
                "ok": False,
                "level": "err",
                "message": f"Cannot reach {ip}:{port} ({exc}).{extra}",
                "latency_ms": None,
            })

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
        mime = "" if is_dir else (mimetypes.guess_type(p.name)[0] or "application/octet-stream")
        return {
            "path": p_str,
            "name": p.name,
            "is_dir": is_dir,
            "size_bytes": size_b,
            "file_count": file_cnt,
            "mime": mime,
            "ext": "FOLDER" if is_dir else (p.suffix.lstrip(".").upper() or "FILE"),
        }

    @app.post("/local/lanshare/pick-file")
    def pick_file():
        guard = _require_local_host()
        if guard:
            return guard
        chosen = _pick_dialog(folder=False)
        meta = _path_meta(chosen)
        if chosen and Path(chosen).is_file():
            resolved = str(Path(chosen).resolve())
            picked_preview_paths.add(resolved)
            meta["preview_url"] = f"/local/lanshare/preview-path?path={quote(resolved, safe='')}"
        return jsonify(meta)

    @app.get("/local/lanshare/preview-path")
    def preview_picked_path():
        guard = _require_local_host()
        if guard:
            return guard
        raw = str(request.args.get("path") or "").strip()
        if not raw:
            return _err(400, "Missing path.")
        try:
            resolved = str(Path(raw).resolve())
        except OSError:
            return _err(400, "Invalid path.")
        if resolved not in picked_preview_paths:
            return _err(403, "Preview only allowed for files picked in this session.")
        p = Path(resolved)
        if not p.exists() or not p.is_file():
            return _err(404, "File not found.")
        mime = mimetypes.guess_type(p.name)[0] or "application/octet-stream"
        return send_file(str(p), mimetype=mime, as_attachment=False)

    @app.post("/local/lanshare/pick-folder")
    def pick_folder():
        guard = _require_local_host()
        if guard:
            return guard
        return jsonify(_path_meta(_pick_dialog(folder=True)))

    @app.post("/local/lanshare/pick-save-dir")
    def pick_save_dir():
        guard = _require_local_host()
        if guard:
            return guard
        chosen = _pick_dialog(folder=True)
        if chosen:
            p = Path(chosen)
            p.mkdir(parents=True, exist_ok=True)
            rx.save_dir = p
            return jsonify({"ok": True, "path": str(p), "save_dir": str(p)})
        return jsonify({"ok": False, "path": "", "save_dir": str(rx.save_dir)})

    @app.post("/local/lanshare/save-dir")
    def set_save_dir():
        guard = _require_local_host()
        if guard:
            return guard
        body = _jbody()
        p = Path(str(body.get("path") or ""))
        p.mkdir(parents=True, exist_ok=True)
        rx.save_dir = p
        return jsonify({"save_dir": str(p)})

    @app.post("/local/lanshare/open-save")
    def open_save():
        guard = _require_local_host()
        if guard:
            return guard
        try:
            opened = _open_folder_windows(rx.save_dir)
            return jsonify({"ok": True, "path": opened})
        except Exception as exc:  # noqa: BLE001
            return _err(500, f"Could not open save folder: {exc}")

    @app.post("/local/lanshare/receiver/toggle")
    def toggle_rx():
        guard = _require_local_host()
        if guard:
            return guard
        if in_cloud:
            return jsonify({"running": False})
        if rx.running:
            rx.stop()
        else:
            try:
                rx.start()
            except OSError as exc:
                return _err(409, f"Could not start Receiver on TCP:{rx.tcp_port} / UDP:{rx.udp_port} ({exc})")
        return jsonify({"running": rx.running})

    def _parse_targets(
        target_ip: str = "",
        target_ips: list[str] | None = None,
        targets: list[dict[str, Any]] | None = None,
        default_port: int = LANSHARE_TCP_PORT,
    ) -> tuple[list[tuple[str, int]], tuple[Any, int] | None]:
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
            return [], _err(400, "Receiver IP is missing. Scan for peers or enter a valid IPv4 address.")
        out: list[tuple[str, int]] = []
        seen: set[tuple[str, int]] = set()
        for ip, pt in raw:
            if not valid_ipv4(ip):
                return [], _err(400, f"Invalid Receiver IPv4 address: {ip!r}")
            if (ip, pt) not in seen:
                seen.add((ip, pt))
                out.append((ip, pt))
        return out, None

    @app.post("/local/lanshare/upload")
    def upload_from_browser():
        """Accept browser/mobile file uploads on local Wi-Fi and save to rx.save_dir or relay to LAN targets."""
        if "file" not in request.files:
            return _err(400, "No file uploaded.")
        up = request.files["file"]
        fname = secure_filename(up.filename or "upload.bin") or "upload.bin"
        rx.save_dir.mkdir(parents=True, exist_ok=True)
        dest = rx.save_dir / fname
        if dest.exists():
            stem, suf = dest.stem, dest.suffix
            n = 2
            while (rx.save_dir / f"{stem}_{n}{suf}").exists():
                n += 1
            fname = f"{stem}_{n}{suf}"
            dest = rx.save_dir / fname
        up.save(str(dest))
        size_b = dest.stat().st_size if dest.exists() else 0
        guessed_mime = up.mimetype or "application/octet-stream"
        if guessed_mime == "application/octet-stream":
            guessed_mime = mimetypes.guess_type(fname)[0] or guessed_mime
        caption = str(request.form.get("caption") or "").strip()[:500]
        msg_id = uuid.uuid4().hex[:12]
        append_message(msg_file, {
            "id": msg_id,
            "kind": "file",
            "direction": "in",
            "peer": request.remote_addr or "Mobile",
            "sender_name": request.form.get("sender_name") or request.remote_addr or "Mobile",
            "text": caption or f"Received {fname}",
            "caption": caption,
            "file_name": fname,
            "file_mime": guessed_mime,
            "file_count": 1,
            "total_bytes": size_b,
            "save_path": str(dest),
            "preview_url": f"/local/lanshare/download/{fname}?inline=1",
            "download_url": f"/local/lanshare/download/{fname}",
            "ts": time.strftime("%H:%M:%S"),
            "mode": "wifi",
            "ok": True,
        })
        return jsonify({"ok": True, "filename": fname, "size_bytes": size_b, "path": str(dest), "mime": guessed_mime})

    @app.get("/local/lanshare/download/<path:filename>")
    def download_local_file(filename: str):
        safe = secure_filename(Path(filename).name)
        if not safe:
            return _err(400, "Invalid filename.")
        target = rx.save_dir / safe
        if not target.exists() or not target.is_file():
            return _err(404, "File not found.")
        inline = request.args.get("inline") == "1"
        return send_from_directory(str(rx.save_dir), safe, as_attachment=not inline)

    @app.get("/local/lanshare/media/<msg_id>")
    def local_media_by_msg(msg_id: str):
        """Serve inline media preview or download for a local sent/received file message."""
        if in_cloud:
            return _err(404, "Not available in cloud mode.")
        hit = None
        for m in rx.get_messages():
            if m.get("id") == msg_id and m.get("kind") == "file":
                hit = m
                break
        if not hit:
            return _err(404, "Media not found.")
        raw_path = hit.get("save_path") or hit.get("file_path") or ""
        if not raw_path:
            return _err(404, "File path unavailable.")
        try:
            target = Path(raw_path).resolve()
            save_root = rx.save_dir.resolve()
        except OSError:
            return _err(404, "Invalid file path.")
        in_save_dir = (target == save_root) or (save_root in target.parents)
        if not in_save_dir and not _is_loopback():
            return _err(403, "Host file preview is restricted to localhost.")
        if not target.exists() or not target.is_file():
            return _err(404, "File no longer exists on disk.")
        mime = hit.get("file_mime") or mimetypes.guess_type(target.name)[0] or "application/octet-stream"
        as_dl = request.args.get("download") == "1"
        resp = send_file(str(target), mimetype=mime, as_attachment=as_dl, download_name=target.name)
        resp.headers["Cache-Control"] = "private, max-age=300"
        return resp

    @app.post("/local/lanshare/send")
    def start_send():
        guard = _require_local_host()
        if guard:
            return guard
        body = _jbody()
        resolved_targets, err_resp = _parse_targets(
            str(body.get("target_ip") or ""),
            body.get("target_ips") or [],
            body.get("targets") or [],
            int(body.get("port") or LANSHARE_TCP_PORT),
        )
        if err_resp:
            return err_resp
        mode = str(body.get("mode") or "")
        mode = mode if mode in ("lan", "wifi") else net_cache["selected_mode"]

        raw_path = str(body.get("path") or "").strip()
        src = Path(raw_path)
        if not raw_path or not src.exists():
            return _err(400, f"File or folder not found: {raw_path}")

        _refresh_net(force=False)
        net = net_cache["net"]
        if any(not ip.startswith("127.") for ip, _ in resolved_targets) and not net[mode]["available"]:
            return _err(400, net[mode]["issue"])

        if tx_state["active"]:
            return _err(409, "Transfer already in progress")

        compress = bool(body.get("compress", False))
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
                    compress=compress,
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
                sent_msg_id = uuid.uuid4().hex[:12]
                is_single_file = src.is_file()
                sent_mime = (mimetypes.guess_type(src.name)[0] or "application/octet-stream") if is_single_file else ""
                append_message(msg_file, {
                    "id": sent_msg_id,
                    "kind": "file",
                    "direction": "out",
                    "peer": ", ".join(ip for ip, _ in resolved_targets),
                    "sender_name": profile_state["display_name"],
                    "text": f"Sent {res['item']}",
                    "file_name": res["item"],
                    "file_mime": sent_mime,
                    "file_count": res["files"],
                    "total_bytes": res["total_bytes"],
                    "mbps": res["mbps"],
                    "file_path": str(src),
                    "preview_url": f"/local/lanshare/media/{sent_msg_id}" if is_single_file else "",
                    "download_url": f"/local/lanshare/media/{sent_msg_id}?download=1" if is_single_file else "",
                    "targets": [{"ip": ip, "port": pt} for ip, pt in resolved_targets],
                    "ts": time.strftime("%H:%M:%S"),
                    "mode": mode,
                    "ok": True,
                })
            except Exception as exc:  # noqa: BLE001
                tx_state.update({"active": False, "stage": "error", "ok": False, "done_msg": f"ERROR: {exc}"})

        threading.Thread(target=_worker, daemon=True).start()
        return jsonify({"started": True, "mode": mode, "target_count": len(resolved_targets)})

    @app.post("/local/lanshare/chat/send")
    def chat_send():
        body = _jbody()
        clean_text = str(body.get("text") or "").strip()
        clean_voice = _clean_voice_b64(body.get("voice_b64") or "")
        if not clean_text and not clean_voice:
            return _err(400, "Message text or voice note cannot be empty.")
        if len(clean_voice) > 4_000_000:
            return _err(400, "Voice note is too large (max ~3 MB).")
        resolved_targets, err_resp = _parse_targets(
            str(body.get("target_ip") or ""),
            body.get("target_ips") or [],
            body.get("targets") or [],
            _safe_int(body.get("port"), LANSHARE_TCP_PORT),
        )
        if err_resp:
            return err_resp
        mode = str(body.get("mode") or "")
        mode = mode if mode in ("lan", "wifi") else net_cache["selected_mode"]
        _refresh_net(force=False)
        net = net_cache["net"]
        if any(not ip.startswith("127.") for ip, _ in resolved_targets) and not net[mode]["available"]:
            return _err(400, net[mode]["issue"])
        entry = send_chat_message(
            resolved_targets,
            clean_text,
            msg_file,
            mode=mode,
            sender_name=profile_state["display_name"],
            voice_b64=clean_voice,
            voice_mime=str(body.get("voice_mime") or "audio/webm"),
            voice_sec=_safe_float(body.get("voice_sec"), 0.0),
            reply_to=_clean_reply_to(body.get("reply_to")),
        )
        return jsonify({
            "ok": entry["ok"],
            "message": entry,
            "delivered": entry.get("delivered", []),
            "failed": entry.get("failed", []),
        })

    @app.post("/local/lanshare/chat/clear")
    def chat_clear():
        guard = _require_local_host()
        if guard:
            return guard
        rx.clear_messages()
        return jsonify({"ok": True})

    @app.post("/local/lanshare/chat/edit")
    def chat_edit():
        guard = _require_local_host()
        if guard:
            return guard
        body = _jbody()
        mid = str(body.get("id") or "")
        text = str(body.get("text") or "")
        targets = body.get("targets") or []
        if not text.strip():
            return _err(400, "Edited message cannot be empty.")
        if not edit_message(msg_file, mid, text):
            return _err(404, "Message not found.")
        if targets:
            tlist = [(str(t.get("ip", "")).strip(), _safe_int(t.get("port"), LANSHARE_TCP_PORT))
                     for t in targets if str(t.get("ip", "")).strip()]
            if tlist:
                send_chat_control(tlist, "edit", mid, text.strip())
        return jsonify({"ok": True})

    @app.post("/local/lanshare/chat/delete")
    def chat_delete():
        guard = _require_local_host()
        if guard:
            return guard
        body = _jbody()
        mid = str(body.get("id") or "")
        for_everyone = bool(body.get("for_everyone", False))
        targets = body.get("targets") or []
        if not delete_message(msg_file, mid):
            return _err(404, "Message not found.")
        if for_everyone and targets:
            tlist = [(str(t.get("ip", "")).strip(), _safe_int(t.get("port"), LANSHARE_TCP_PORT))
                     for t in targets if str(t.get("ip", "")).strip()]
            if tlist:
                send_chat_control(tlist, "delete", mid)
        return jsonify({"ok": True})

    @app.post("/local/lanshare/role")
    def set_role():
        guard = _require_local_host()
        if guard:
            return guard
        body = _jbody()
        r = str(body.get("role") or "")
        if r not in ("both", "server", "client"):
            return _err(400, "Role must be 'both', 'server', or 'client'")
        role_state["role"] = r
        if r in ("both", "server") and not rx.running and not in_cloud:
            try:
                rx.start()
            except OSError:
                pass
        return jsonify({"role": role_state["role"], "receiver_running": rx.running})

    @app.post("/local/lanshare/profile")
    def set_profile():
        guard = _require_local_host()
        if guard:
            return guard
        body = _jbody()
        clean = str(body.get("display_name") or "").strip()[:40]
        if not clean:
            return _err(400, "Display name cannot be empty.")
        profile_state["display_name"] = clean
        if "avatar_url" in body:
            profile_state["avatar_url"] = sanitize_avatar_url(body.get("avatar_url"))
        if not in_cloud:
            try:
                profile_file.parent.mkdir(parents=True, exist_ok=True)
                profile_file.write_text(
                    json.dumps({
                        "display_name": clean,
                        "lock_pin": profile_state.get("lock_pin", ""),
                        "avatar_url": profile_state.get("avatar_url", ""),
                    }),
                    encoding="utf-8",
                )
            except OSError:
                pass
        return jsonify({"ok": True, "display_name": clean, "avatar_url": profile_state.get("avatar_url", "")})

    @app.post("/local/lanshare/peer/state")
    def set_peer_state():
        guard = _require_local_host()
        if guard:
            return guard
        body = _jbody()
        ip = str(body.get("ip") or "").strip()
        if not ip:
            return _err(400, "Peer IP is required.")
        with peers_lock:
            cur = saved_peers.get(ip, {
                "ip": ip,
                "port": _safe_int(body.get("port"), LANSHARE_TCP_PORT),
                "hostname": str(body.get("hostname") or ip),
                "transport": net_cache.get("selected_mode", "wifi"),
                "last_seen": time.strftime("%H:%M"),
                "archived": False,
                "locked": False,
            })
            if body.get("archived") is not None:
                cur["archived"] = bool(body.get("archived"))
            if body.get("locked") is not None:
                cur["locked"] = bool(body.get("locked"))
            if body.get("custom_name") is not None:
                cur["custom_name"] = str(body.get("custom_name")).strip()[:40]
            if body.get("hostname") and not cur.get("remote_name"):
                cur["remote_name"] = str(body.get("hostname"))
            cur["hostname"] = cur.get("custom_name") or cur.get("remote_name") or ip
            saved_peers[ip] = cur
            _persist_peers()
        return jsonify({"ok": True, "peer": cur})

    @app.post("/local/lanshare/lock-pin")
    def set_lock_pin():
        guard = _require_local_host()
        if guard:
            return guard
        body = _jbody()
        pin = str(body.get("pin") or "").strip()[:12]
        if not pin:
            return _err(400, "PIN cannot be empty.")
        profile_state["lock_pin"] = pin
        if not in_cloud:
            try:
                profile_file.parent.mkdir(parents=True, exist_ok=True)
                profile_file.write_text(
                    json.dumps({
                        "display_name": profile_state["display_name"],
                        "lock_pin": pin,
                        "avatar_url": profile_state.get("avatar_url", ""),
                    }),
                    encoding="utf-8",
                )
            except OSError:
                pass
        return jsonify({"ok": True, "has_lock_pin": True})

    @app.post("/local/lanshare/unlock")
    def verify_lock_pin():
        body = _jbody()
        saved = profile_state.get("lock_pin", "")
        if not saved or str(body.get("pin") or "").strip() == saved:
            return jsonify({"ok": True})
        return _err(403, "Incorrect PIN.")

    @app.post("/local/lanshare/netsetup")
    def netsetup_endpoint():
        guard = _require_local_host()
        if guard:
            return guard
        body = _jbody()
        action = str(body.get("action") or "")
        allowed = ("analyze", "set", "firewall", "revert", "test", "wizard")
        if action not in allowed:
            return _err(400, f"Invalid netsetup action: {action}")
        dry_run = bool(body.get("dry_run", False))
        needs_admin = action in ("set", "firewall", "revert", "wizard") and not dry_run
        if needs_admin and os.name == "nt" and not is_admin():
            res = _run_elevated_netsetup(body)
        else:
            res = run_netsetup_action(
                action=action,
                role=str(body.get("role") or "client"),
                adapter=str(body.get("adapter") or ""),
                ip=str(body.get("ip") or ""),
                prefix=int(body.get("prefix") or 24),
                peer=str(body.get("peer") or ""),
                dry_run=dry_run,
                force=bool(body.get("force", False)),
            )
        if action in ("firewall", "wizard") and not dry_run:
            fw_state["ok"] = firewall_rules_present()
        _refresh_net(force=True)
        net = net_cache["net"]
        mode = net_cache["selected_mode"]
        return jsonify({
            **res,
            "selected_mode": mode,
            "network": net,
            "network_alert": _compute_alert(mode, net),
        })

    _wifi_ssid_cache: dict[str, Any] = {"ts": 0.0, "ssid": ""}
    _NO_WIN_FLAG = 0x08000000 if os.name == "nt" else 0

    def _detect_windows_wifi_ssid(force: bool = False) -> str:
        if in_cloud or os.name != "nt":
            return ""
        now_m = time.monotonic()
        if not force and (now_m - float(_wifi_ssid_cache["ts"])) < 4.0:
            return str(_wifi_ssid_cache["ssid"])
        ssid = ""
        try:
            res = subprocess.run(
                ["netsh", "wlan", "show", "interfaces"],
                capture_output=True,
                text=True,
                timeout=2.5,
                check=False,
                creationflags=_NO_WIN_FLAG,
            )
            for line in (res.stdout or "").splitlines():
                stripped = line.strip()
                if stripped.startswith("SSID") and not stripped.startswith("BSSID") and ":" in stripped:
                    val = stripped.split(":", 1)[1].strip()
                    if val:
                        ssid = val[:48]
                        break
        except Exception:  # noqa: BLE001
            ssid = ""
        if not ssid:
            try:
                ps = subprocess.run(
                    [
                        "powershell", "-NoProfile", "-NonInteractive", "-Command",
                        "(Get-NetConnectionProfile | Where-Object { $_.IPv4Connectivity -ne 'Disconnected' } | Select-Object -First 1 -ExpandProperty Name)",
                    ],
                    capture_output=True,
                    text=True,
                    timeout=3.0,
                    check=False,
                    creationflags=_NO_WIN_FLAG,
                )
                val = (ps.stdout or "").strip().splitlines()[0].strip() if (ps.stdout or "").strip() else ""
                if val and val.lower() not in ("unidentified network", "network"):
                    ssid = val[:48]
            except Exception:  # noqa: BLE001
                pass
        _wifi_ssid_cache["ts"] = now_m
        _wifi_ssid_cache["ssid"] = ssid
        return ssid

    def _list_windows_wifi_networks() -> list[dict[str, Any]]:
        if in_cloud or os.name != "nt":
            return []
        out: list[dict[str, Any]] = []
        seen: set[str] = set()
        try:
            res = subprocess.run(
                ["netsh", "wlan", "show", "networks", "mode=bssid"],
                capture_output=True,
                text=True,
                timeout=3.0,
                check=False,
                creationflags=_NO_WIN_FLAG,
            )
            cur_ssid = ""
            cur_sig = ""
            for line in (res.stdout or "").splitlines():
                s = line.strip()
                if s.startswith("SSID ") and ":" in s:
                    if cur_ssid and cur_ssid.lower() not in seen:
                        seen.add(cur_ssid.lower())
                        out.append({"ssid": cur_ssid[:48], "signal": cur_sig, "connected": False})
                    cur_ssid = s.split(":", 1)[1].strip()
                    cur_sig = ""
                elif s.startswith("Signal") and ":" in s and not cur_sig:
                    cur_sig = s.split(":", 1)[1].strip()
            if cur_ssid and cur_ssid.lower() not in seen:
                seen.add(cur_ssid.lower())
                out.append({"ssid": cur_ssid[:48], "signal": cur_sig, "connected": False})
        except Exception:  # noqa: BLE001
            pass
        return out

    @app.get("/local/lanshare/status")
    def status():
        if not in_cloud and time.monotonic() - net_cache["ts"] > 8.0 and not net_cache["refreshing"]:
            threading.Thread(target=_refresh_net, daemon=True).start()
        net = net_cache["net"]
        mode = net_cache["selected_mode"]
        mode_ip = net[mode]["ip"] if mode in net and net[mode]["ip"] else ""
        fallback_ip = net["lan"]["ip"] or net["wifi"]["ip"] or ""
        display_ip = mode_ip or fallback_ip or "127.0.0.1"
        ip_missing = False if in_cloud else (not net[mode]["available"])
        raw_hist = [] if in_cloud else read_history(history_file)
        norm_hist = [
            {
                **row,
                "mb": row.get("mb", round(float(row.get("bytes", 0)) / (1024 * 1024), 2)),
                "ok": row.get("ok", str(row.get("status", "")).upper() == "OK"),
            }
            for row in raw_hist
        ]
        return jsonify({
            "cloud_mode": in_cloud,
            "wifi_ssid": _detect_windows_wifi_ssid(),
            "ui_version": ui_version,
            "ui_port": request.host.split(":")[-1] if ":" in request.host else "8446",
            "role": role_state["role"],
            "display_name": profile_state["display_name"],
            "avatar_url": profile_state.get("avatar_url", ""),
            "has_lock_pin": bool(profile_state.get("lock_pin")),
            "is_admin": False if in_cloud else is_admin(),
            "super_admin": bool(_current_admin()),
            "policies": admin.public_policies(),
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
            "history": norm_hist,
            "messages": [] if in_cloud else rx.get_messages(),
            "peers": [] if in_cloud else _merged_peers_list(),
        })

    return app


def _serve_flask(app: Flask, host: str, port: int) -> None:
    try:
        import waitress
        waitress.serve(app, host=host, port=port, threads=16)
    except ImportError:
        from werkzeug.serving import make_server
        make_server(host, port, app, threaded=True).serve_forever()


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
    _serve_flask(app, "0.0.0.0", ui_port)
    return 0


if __name__ == "__main__":
    sys.exit(main())
