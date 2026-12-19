"""TCP socket Sender and Receiver engines for LANShare with history logging & zip compression."""

from __future__ import annotations

import concurrent.futures
import hashlib
import json
import mimetypes
import os
import shutil
import socket
import tempfile
import threading
import time
import uuid
import zipfile
from pathlib import Path
from typing import Any, Callable

from shared.netinfo import ip_for_peer, network_modes_status, primary_lan_ip
from .protocol import (
    CHUNK_SIZE, FT_ACK, FT_BATCH_END, FT_CHAT, FT_FILE_DATA, FT_FILE_END, FT_FILE_HDR,
    FT_META, FT_PING, FT_PROGRESS,
    LANSHARE_TCP_PORT, LANSHARE_UDP_PORT, PeerDiscoveryResponder,
    recv_frame, recv_initial_frame, safe_rel_path, send_frame, sha256_file,
)

_HISTORY_LOCK = threading.Lock()
_MSG_LOCK = threading.Lock()


def append_history(history_file: Path, entry: dict[str, Any]) -> None:
    with _HISTORY_LOCK:
        history_file.parent.mkdir(parents=True, exist_ok=True)
        items: list[dict[str, Any]] = []
        if history_file.exists():
            try:
                items = json.loads(history_file.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                items = []
        items.insert(0, entry)
        history_file.write_text(json.dumps(items[:100], indent=2), encoding="utf-8")


def read_history(history_file: Path) -> list[dict[str, Any]]:
    with _HISTORY_LOCK:
        if not history_file.exists():
            return []
        try:
            return json.loads(history_file.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            return []


def append_message(msg_file: Path, entry: dict[str, Any]) -> None:
    with _MSG_LOCK:
        msg_file.parent.mkdir(parents=True, exist_ok=True)
        items: list[dict[str, Any]] = []
        if msg_file.exists():
            try:
                items = json.loads(msg_file.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                items = []
        items.append(entry)
        msg_file.write_text(json.dumps(items[-200:], indent=2), encoding="utf-8")


def edit_message(msg_file: Path, msg_id: str, new_text: str) -> bool:
    """Update a message's text in place by ID and mark it edited."""
    clean = new_text.strip()
    if not clean or not msg_id:
        return False
    with _MSG_LOCK:
        if not msg_file.exists():
            return False
        try:
            rows = json.loads(msg_file.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            return False
        changed = False
        for row in rows:
            if row.get("id") == msg_id:
                row["text"] = clean
                row["edited"] = True
                changed = True
                break
        if changed:
            msg_file.write_text(json.dumps(rows, indent=2), encoding="utf-8")
        return changed


def delete_message(msg_file: Path, msg_id: str) -> bool:
    """Delete a message or file entry by ID from the message store."""
    if not msg_id:
        return False
    with _MSG_LOCK:
        if not msg_file.exists():
            return False
        try:
            rows = json.loads(msg_file.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            return False
        kept = [r for r in rows if r.get("id") != msg_id]
        if len(kept) == len(rows):
            return False
        msg_file.write_text(json.dumps(kept, indent=2), encoding="utf-8")
        return True


def read_messages(msg_file: Path) -> list[dict[str, Any]]:
    with _MSG_LOCK:
        if not msg_file.exists():
            return []
        try:
            return json.loads(msg_file.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            return []


class LanShareReceiver:
    """Listens on TCP for incoming files/folders and saves them preserving relative paths."""

    def __init__(
        self,
        save_dir: Path,
        history_file: Path,
        tcp_port: int = LANSHARE_TCP_PORT,
        udp_port: int = LANSHARE_UDP_PORT,
        msg_file: Path | None = None,
        display_name_fn: Callable[[], str] | None = None,
    ) -> None:
        self.save_dir = save_dir
        self.history_file = history_file
        self.msg_file = msg_file or history_file.with_name("lanshare_messages.json")
        self.tcp_port = tcp_port
        self.udp_port = udp_port
        self._display_name_fn = display_name_fn or socket.gethostname
        self._sock: socket.socket | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._discovery: PeerDiscoveryResponder | None = None
        self._peer_info_fn: Callable[[str], dict[str, Any]] | None = None
        self.running = False
        self.progress: dict[str, Any] = {
            "active": False,
            "stage": "idle",
            "file": "",
            "received_bytes": 0,
            "total_bytes": 0,
            "remaining_bytes": 0,
            "percent": 0.0,
            "mbps": 0.0,
            "eta_s": 0,
            "files_done": 0,
            "total_files": 0,
            "peer": "",
            "mode": "",
            "done_msg": "",
            "ok": True,
            "synced": True,
        }

    def get_messages(self) -> list[dict[str, Any]]:
        return read_messages(self.msg_file)

    def record_message(self, entry: dict[str, Any]) -> None:
        append_message(self.msg_file, entry)

    def clear_messages(self) -> None:
        with _MSG_LOCK:
            self.msg_file.parent.mkdir(parents=True, exist_ok=True)
            self.msg_file.write_text("[]", encoding="utf-8")

    def start(self) -> None:
        if self.running:
            return
        self.save_dir.mkdir(parents=True, exist_ok=True)
        self._stop.clear()
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("0.0.0.0", self.tcp_port))
        srv.listen(8)
        srv.settimeout(0.5)
        self._sock = srv
        self.running = True

        self._thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._thread.start()

        # Warm adapter snapshot once so discovery responder replies immediately (<1ms)
        modes = network_modes_status()
        cached_link_ip = primary_lan_ip()
        lan_ip = modes["lan"]["ip"] if modes["lan"]["available"] else ""
        wifi_ip = modes["wifi"]["ip"] if modes["wifi"]["available"] else ""
        hostname = socket.gethostname()

        def _peer_info(peer: str) -> dict[str, Any]:
            m = network_modes_status()
            l_ip = m["lan"]["ip"] if m["lan"]["available"] else lan_ip
            w_ip = m["wifi"]["ip"] if m["wifi"]["available"] else wifi_ip
            return {
                "hostname": self._display_name_fn() or hostname,
                "ip": ip_for_peer(peer) or cached_link_ip,
                "lan_ip": l_ip,
                "wifi_ip": w_ip,
                "port": self.tcp_port,
            }

        self._peer_info_fn = _peer_info
        self._discovery = PeerDiscoveryResponder(_peer_info, port=self.udp_port)
        self._discovery.start()

    def stop(self) -> None:
        self._stop.set()
        self.running = False
        if self._discovery:
            self._discovery.stop()
            self._discovery = None
        if self._sock:
            try:
                self._sock.close()
            except OSError:
                pass
            self._sock = None
        if self._thread:
            self._thread.join(timeout=2)

    def _accept_loop(self) -> None:
        assert self._sock is not None
        while not self._stop.is_set():
            try:
                conn, addr = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._handle_conn, args=(conn, addr), daemon=True).start()

    def _handle_conn(self, conn: socket.socket, addr) -> None:
        t0 = time.perf_counter()
        last_emit = 0.0
        last_int_pct = -1
        saved_count = 0
        total_bytes_received = 0
        root_name = "transfer"
        compressed = False
        mode = ""
        expected_total = 0
        total_files = 0
        try:
            try:
                conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass
            with conn:
                conn.settimeout(15.0)
                init = recv_initial_frame(conn)
                if init is None:
                    return
                conn.settimeout(None)
                ft, payload = init
                if ft == FT_PING:
                    reply: dict[str, Any] = {"ok": True, "pong": True, "port": self.tcp_port}
                    if self._peer_info_fn:
                        try:
                            reply.update(self._peer_info_fn(addr[0]))
                        except Exception:  # noqa: BLE001
                            pass
                    try:
                        send_frame(conn, FT_ACK, json.dumps(reply).encode("utf-8"))
                    except OSError:
                        pass
                    return
                if ft == FT_CHAT:
                    chat = json.loads(payload.decode("utf-8"))
                    action = str(chat.get("action") or "msg")
                    if action == "edit":
                        edit_message(self.msg_file, str(chat.get("target_id") or ""), str(chat.get("text") or ""))
                        try:
                            send_frame(conn, FT_ACK, json.dumps({"ok": True}).encode("utf-8"))
                        except OSError:
                            pass
                        return
                    if action == "delete":
                        delete_message(self.msg_file, str(chat.get("target_id") or ""))
                        try:
                            send_frame(conn, FT_ACK, json.dumps({"ok": True}).encode("utf-8"))
                        except OSError:
                            pass
                        return
                    msg_id = str(chat.get("id") or uuid.uuid4().hex[:12])
                    voice_b64 = str(chat.get("voice_b64") or "")
                    voice_mime = str(chat.get("voice_mime") or "audio/webm") if voice_b64 else ""
                    voice_sec = float(chat.get("voice_sec") or 0.0) if voice_b64 else 0.0
                    entry = {
                        "id": msg_id,
                        "kind": str(chat.get("kind") or "text"),
                        "direction": "in",
                        "peer": addr[0],
                        "sender_name": str(chat.get("sender_name") or addr[0]),
                        "text": str(chat.get("text") or ""),
                        "voice_b64": voice_b64,
                        "voice_mime": voice_mime,
                        "voice_sec": voice_sec,
                        "reply_to": chat.get("reply_to") if isinstance(chat.get("reply_to"), dict) else None,
                        "ts": str(chat.get("ts") or time.strftime("%H:%M:%S")),
                        "mode": str(chat.get("mode") or "wifi"),
                        "ok": True,
                    }
                    self.record_message(entry)
                    try:
                        send_frame(conn, FT_ACK, json.dumps({
                            "ok": True,
                            "id": msg_id,
                            "receiver_name": self._display_name_fn() or socket.gethostname(),
                        }).encode("utf-8"))
                    except OSError:
                        pass
                    return
                if ft != FT_META:
                    raise ValueError("Expected FT_META")
                meta = json.loads(payload.decode("utf-8"))
                root_name = meta.get("root_name", "transfer")
                compressed = bool(meta.get("compressed", False))
                expected_total = max(0, int(meta.get("total_bytes", 0)))
                total_files = int(meta.get("file_count", 0))
                mode = str(meta.get("mode", ""))

                def _emit(stage: str, file_label: str, force: bool = False) -> None:
                    nonlocal last_emit, last_int_pct
                    now = time.perf_counter()
                    dt = max(1e-3, now - t0)
                    rate_bps = total_bytes_received / dt
                    mbps = round(rate_bps / (1024 * 1024), 2)
                    rem = max(0, expected_total - total_bytes_received)
                    eta_s = int(rem / rate_bps) if rate_bps > 1.0 else 0
                    if stage == "complete":
                        pct = 100.0
                    elif expected_total > 0:
                        pct = round(min(99.9, (total_bytes_received / expected_total) * 100.0), 1)
                    else:
                        pct = 0.0
                    snap = {
                        "active": stage not in ("complete", "error", "idle"),
                        "stage": stage,
                        "file": file_label,
                        "received_bytes": total_bytes_received,
                        "total_bytes": expected_total,
                        "remaining_bytes": rem,
                        "percent": pct,
                        "mbps": mbps,
                        "eta_s": eta_s,
                        "files_done": saved_count,
                        "total_files": total_files,
                        "peer": addr[0],
                        "mode": mode,
                        "done_msg": self.progress.get("done_msg", "") if stage == "complete" else "",
                        "ok": stage != "error",
                        "synced": True,
                    }
                    self.progress = snap
                    cur_int_pct = int(pct)
                    if force or cur_int_pct > last_int_pct or (now - last_emit) >= 0.12:
                        last_emit = now
                        last_int_pct = cur_int_pct
                        try:
                            send_frame(conn, FT_PROGRESS, json.dumps(snap).encode("utf-8"))
                        except OSError:
                            pass

                _emit("transferring", root_name, force=True)

                cur_file = None
                cur_tmp: Path | None = None
                cur_dst: Path | None = None
                cur_hash = None
                cur_expected_sha = ""
                cur_expected_size = 0
                cur_written = 0
                cur_rel = root_name

                while True:
                    ft, payload = recv_frame(conn)
                    if ft == FT_FILE_HDR:
                        hdr = json.loads(payload.decode("utf-8"))
                        rel = safe_rel_path(hdr["rel_path"])
                        cur_rel = str(rel)
                        cur_dst = self.save_dir / rel
                        cur_dst.parent.mkdir(parents=True, exist_ok=True)
                        cur_tmp = cur_dst.with_suffix(cur_dst.suffix + ".part")
                        cur_file = cur_tmp.open("wb")
                        cur_hash = hashlib.sha256()
                        cur_expected_sha = hdr["sha256"]
                        cur_expected_size = int(hdr["size"])
                        cur_written = 0
                        _emit("transferring", cur_rel, force=False)
                    elif ft == FT_FILE_DATA:
                        if cur_file is None:
                            raise ValueError("Unexpected FT_FILE_DATA")
                        cur_file.write(payload)
                        cur_hash.update(payload)
                        cur_written += len(payload)
                        total_bytes_received += len(payload)
                        _emit("transferring", cur_rel, force=False)
                    elif ft == FT_FILE_END:
                        if cur_file is not None and cur_tmp is not None and cur_dst is not None:
                            cur_file.close()
                            cur_file = None
                            _emit("verifying", cur_rel, force=True)
                            if cur_written != cur_expected_size or cur_hash.hexdigest() != cur_expected_sha:
                                cur_tmp.unlink(missing_ok=True)
                                raise ValueError(f"Integrity mismatch on {cur_dst.name}")
                            cur_tmp.replace(cur_dst)
                            if compressed and cur_dst.suffix.lower() == ".zip":
                                if meta.get("is_file"):
                                    saved_count += 1
                                else:
                                    _emit("extracting", cur_rel, force=True)
                                    target_dir = self.save_dir / safe_rel_path(root_name)
                                    target_dir.mkdir(parents=True, exist_ok=True)
                                    with zipfile.ZipFile(cur_dst, "r") as zf:
                                        for member in zf.infolist():
                                            if not member.is_dir():
                                                dest = target_dir / safe_rel_path(member.filename)
                                                dest.parent.mkdir(parents=True, exist_ok=True)
                                                with zf.open(member) as src_f, dest.open("wb") as out_f:
                                                    shutil.copyfileobj(src_f, out_f)
                                                saved_count += 1
                            else:
                                saved_count += 1
                            _emit("transferring", cur_rel, force=True)
                    elif ft == FT_BATCH_END:
                        break

                dt = max(1e-3, time.perf_counter() - t0)
                mbps = round((total_bytes_received / (1024 * 1024)) / dt, 2)
                done_msg = (
                    f"Received {root_name} ({saved_count} files, "
                    f"{total_bytes_received / (1024 * 1024):.2f} MB) @ {mbps} MB/s in {round(dt, 2)}s"
                )
                self.progress = {
                    "active": False,
                    "stage": "complete",
                    "file": root_name,
                    "received_bytes": total_bytes_received,
                    "total_bytes": max(expected_total, total_bytes_received),
                    "remaining_bytes": 0,
                    "percent": 100.0,
                    "mbps": mbps,
                    "eta_s": 0,
                    "files_done": saved_count,
                    "total_files": max(total_files, saved_count),
                    "peer": addr[0],
                    "mode": mode,
                    "done_msg": done_msg,
                    "ok": True,
                    "synced": True,
                }
                send_frame(conn, FT_ACK, json.dumps({
                    "ok": True,
                    "saved_count": saved_count,
                    "total_bytes": total_bytes_received,
                    "mbps": mbps,
                    "elapsed_s": round(dt, 2),
                }).encode("utf-8"))
                append_history(self.history_file, {
                    "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "direction": "Received",
                    "peer": addr[0],
                    "mode": mode or "lan",
                    "item": root_name,
                    "files": saved_count,
                    "bytes": total_bytes_received,
                    "mbps": mbps,
                    "status": "OK",
                })
                msg_id = uuid.uuid4().hex[:12]
                saved_target = self.save_dir / root_name
                guessed_mime = (mimetypes.guess_type(root_name)[0] or "application/octet-stream") if saved_target.is_file() else ""
                self.record_message({
                    "id": msg_id,
                    "kind": "file",
                    "direction": "in",
                    "peer": addr[0],
                    "sender_name": str(meta.get("sender_name") or addr[0]),
                    "text": f"Sent file: {root_name}",
                    "file_name": root_name,
                    "file_mime": guessed_mime,
                    "file_count": saved_count,
                    "total_bytes": total_bytes_received,
                    "mbps": mbps,
                    "save_path": str(saved_target),
                    "preview_url": f"/local/lanshare/media/{msg_id}" if saved_target.is_file() else "",
                    "download_url": f"/local/lanshare/media/{msg_id}?download=1" if saved_target.is_file() else "",
                    "ts": time.strftime("%H:%M:%S"),
                    "mode": mode or "wifi",
                    "ok": True,
                })
        except Exception as exc:  # noqa: BLE001
            self.progress.update({
                "active": False,
                "stage": "error",
                "ok": False,
                "done_msg": f"ERROR: {exc}",
            })
            try:
                send_frame(conn, FT_ACK, json.dumps({"ok": False, "error": str(exc)}).encode("utf-8"))
            except Exception:  # noqa: BLE001
                pass
            append_history(self.history_file, {
                "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                "direction": "Received",
                "peer": addr[0],
                "mode": mode or "lan",
                "item": root_name,
                "files": saved_count,
                "bytes": total_bytes_received,
                "mbps": 0.0,
                "status": f"ERROR: {exc}",
            })


def send_path(
    target_ip: str,
    source_path: Path,
    history_file: Path,
    port: int = LANSHARE_TCP_PORT,
    compress: bool = False,
    progress_cb: Callable[[int, int, float, str], None] | None = None,
    mode: str = "lan",
    progress_detail_cb: Callable[[dict[str, Any]], None] | None = None,
    sender_name: str = "",
) -> dict[str, Any]:
    """Send a single file or an entire folder over a direct TCP socket with server-synced progress."""
    source_path = source_path.resolve()
    if not source_path.exists():
        raise FileNotFoundError(source_path)

    tmp_zip: Path | None = None
    files_to_send: list[tuple[Path, str]] = []

    def _emit_detail(payload: dict[str, Any]) -> None:
        if progress_detail_cb:
            progress_detail_cb(payload)

    if source_path.is_file():
        if compress:
            root_name = f"{source_path.stem}.zip"
            _emit_detail({
                "stage": "packaging",
                "file": root_name,
                "sent_bytes": 0,
                "total_bytes": 1,
                "remaining_bytes": 1,
                "percent": 0.0,
                "mbps": 0.0,
                "eta_s": 0,
                "files_done": 0,
                "total_files": 1,
                "synced": False,
            })
            tmp_zip = Path(tempfile.gettempdir()) / f"lanshare_send_{os.getpid()}_{uuid.uuid4().hex[:8]}_{root_name}"
            with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as zf:
                zf.write(source_path, arcname=source_path.name)
            files_to_send = [(tmp_zip, root_name)]
        else:
            files_to_send = [(source_path, source_path.name)]
            root_name = source_path.name
    else:
        root_name = source_path.name
        if compress:
            _emit_detail({
                "stage": "packaging",
                "file": f"{root_name}.zip",
                "sent_bytes": 0,
                "total_bytes": 1,
                "remaining_bytes": 1,
                "percent": 0.0,
                "mbps": 0.0,
                "eta_s": 0,
                "files_done": 0,
                "total_files": 1,
                "synced": False,
            })
            tmp_zip = Path(tempfile.gettempdir()) / f"lanshare_send_{os.getpid()}_{uuid.uuid4().hex[:8]}_{root_name}.zip"
            with zipfile.ZipFile(tmp_zip, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                for p in sorted(source_path.rglob("*")):
                    if p.is_file():
                        zf.write(p, arcname=p.relative_to(source_path).as_posix())
            files_to_send = [(tmp_zip, f"{root_name}.zip")]
        else:
            files_to_send = [
                (p, f"{root_name}/{p.relative_to(source_path).as_posix()}")
                for p in sorted(source_path.rglob("*")) if p.is_file()
            ]

    total_bytes = sum(p.stat().st_size for p, _ in files_to_send)
    total_files = len(files_to_send)
    t0 = time.perf_counter()
    sent_bytes = 0

    try:
        _emit_detail({
            "stage": "connecting",
            "file": root_name,
            "sent_bytes": 0,
            "total_bytes": total_bytes,
            "remaining_bytes": total_bytes,
            "percent": 0.0,
            "mbps": 0.0,
            "eta_s": 0,
            "files_done": 0,
            "total_files": total_files,
            "synced": False,
        })
        with socket.create_connection((target_ip, port), timeout=15.0) as sock:
            sock.settimeout(None)
            try:
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 256 * 1024)
            except OSError:
                pass

            state_lock = threading.Lock()
            server_prog: dict[str, Any] = {}
            ack_box: dict[str, Any] = {}
            ack_event = threading.Event()

            def _reader() -> None:
                try:
                    while True:
                        ft, payload = recv_frame(sock)
                        if ft == FT_PROGRESS:
                            sp = json.loads(payload.decode("utf-8"))
                            with state_lock:
                                server_prog.clear()
                                server_prog.update(sp)
                            rb = int(sp.get("received_bytes", 0))
                            tb = max(1, int(sp.get("total_bytes", total_bytes)))
                            mbps_srv = float(sp.get("mbps", 0.0))
                            f_lbl = str(sp.get("file", root_name))
                            if progress_cb:
                                progress_cb(rb, tb, mbps_srv, f_lbl)
                            _emit_detail({
                                "stage": sp.get("stage", "transferring"),
                                "file": f_lbl,
                                "sent_bytes": rb,
                                "total_bytes": int(sp.get("total_bytes", total_bytes)),
                                "remaining_bytes": int(sp.get("remaining_bytes", max(0, total_bytes - rb))),
                                "percent": float(sp.get("percent", 0.0)),
                                "mbps": mbps_srv,
                                "eta_s": int(sp.get("eta_s", 0)),
                                "files_done": int(sp.get("files_done", 0)),
                                "total_files": int(sp.get("total_files", total_files)),
                                "synced": True,
                            })
                        elif ft == FT_ACK:
                            ack_box["ack"] = json.loads(payload.decode("utf-8"))
                            ack_event.set()
                            return
                except Exception as exc:  # noqa: BLE001
                    ack_box["err"] = str(exc)
                    ack_event.set()

            reader_t = threading.Thread(target=_reader, daemon=True)
            reader_t.start()

            meta = {
                "root_name": root_name,
                "compressed": compress,
                "is_file": source_path.is_file(),
                "sender_name": sender_name.strip() or socket.gethostname(),
                "total_bytes": total_bytes,
                "file_count": total_files,
                "mode": mode,
            }
            send_frame(sock, FT_META, json.dumps(meta).encode("utf-8"))

            for idx, (full, rel) in enumerate(files_to_send):
                size = full.stat().st_size
                digest = sha256_file(full)
                send_frame(sock, FT_FILE_HDR, json.dumps({"rel_path": rel, "size": size, "sha256": digest}).encode("utf-8"))
                with full.open("rb") as f:
                    while chunk := f.read(CHUNK_SIZE):
                        send_frame(sock, FT_FILE_DATA, chunk)
                        sent_bytes += len(chunk)
                        with state_lock:
                            has_srv = bool(server_prog)
                            sp_copy = dict(server_prog) if has_srv else None
                        if sp_copy is None:
                            dt = max(1e-3, time.perf_counter() - t0)
                            rate_bps = sent_bytes / dt
                            mbps_loc = round(rate_bps / (1024 * 1024), 2)
                            pct_loc = round(min(99.5, (sent_bytes / max(1, total_bytes)) * 100.0), 1)
                            rem_loc = max(0, total_bytes - sent_bytes)
                            eta_loc = int(rem_loc / rate_bps) if rate_bps > 1.0 else 0
                            if progress_cb:
                                progress_cb(sent_bytes, max(1, total_bytes), mbps_loc, rel)
                            _emit_detail({
                                "stage": "transferring",
                                "file": rel,
                                "sent_bytes": sent_bytes,
                                "total_bytes": total_bytes,
                                "remaining_bytes": rem_loc,
                                "percent": pct_loc,
                                "mbps": mbps_loc,
                                "eta_s": eta_loc,
                                "files_done": idx,
                                "total_files": total_files,
                                "synced": False,
                            })
                send_frame(sock, FT_FILE_END, b"")

            send_frame(sock, FT_BATCH_END, b"")
            if not ack_event.wait(timeout=120.0):
                raise TimeoutError("Timed out waiting for Receiver confirmation (FT_ACK)")
            reader_t.join(timeout=1.0)
            if "ack" not in ack_box:
                raise RuntimeError(ack_box.get("err", "Missing transfer ACK"))
            ack = ack_box["ack"]
            if not ack.get("ok"):
                raise RuntimeError(ack.get("error", "Receiver error"))

        dt = max(1e-3, time.perf_counter() - t0)
        mbps = float(ack.get("mbps") or round((total_bytes / (1024 * 1024)) / dt, 2))
        saved_files = int(ack.get("saved_count", len(files_to_send)))
        _emit_detail({
            "stage": "complete",
            "file": root_name,
            "sent_bytes": total_bytes,
            "total_bytes": total_bytes,
            "remaining_bytes": 0,
            "percent": 100.0,
            "mbps": mbps,
            "eta_s": 0,
            "files_done": saved_files,
            "total_files": max(total_files, saved_files),
            "synced": True,
        })
        append_history(history_file, {
            "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
            "direction": "Sent",
            "peer": target_ip,
            "mode": mode,
            "item": root_name,
            "files": saved_files,
            "bytes": total_bytes,
            "mbps": mbps,
            "status": "OK",
        })
        return {
            "ok": True,
            "item": root_name,
            "files": saved_files,
            "total_bytes": total_bytes,
            "mbps": mbps,
            "elapsed_s": round(dt, 2),
        }
    finally:
        if tmp_zip:
            tmp_zip.unlink(missing_ok=True)


def send_chat_message(
    targets: list[tuple[str, int]],
    text: str,
    msg_file: Path,
    mode: str = "wifi",
    sender_name: str = "",
    voice_b64: str = "",
    voice_mime: str = "audio/webm",
    voice_sec: float = 0.0,
    reply_to: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Send a chat / broadcast or voice message concurrently to receivers over TCP FT_CHAT."""
    clean_text = text.strip()
    clean_voice = voice_b64.strip()
    if not clean_text and not clean_voice:
        raise ValueError("Message text or voice note cannot be empty")
    if clean_voice and not clean_text:
        clean_text = f"Voice message ({max(1, round(voice_sec))}s)"
    uniq: list[tuple[str, int]] = []
    seen: set[tuple[str, int]] = set()
    for ip, port in targets:
        k = (ip.strip(), int(port))
        if k[0] and k not in seen:
            seen.add(k)
            uniq.append(k)
    if not uniq:
        raise ValueError("No target devices selected")

    msg_id = uuid.uuid4().hex[:12]
    ts = time.strftime("%H:%M:%S")
    sender_name = sender_name.strip() or socket.gethostname()
    frame_payload = json.dumps({
        "id": msg_id,
        "action": "msg",
        "sender_name": sender_name,
        "text": clean_text,
        "voice_b64": clean_voice,
        "voice_mime": voice_mime if clean_voice else "",
        "voice_sec": float(voice_sec) if clean_voice else 0.0,
        "reply_to": reply_to if isinstance(reply_to, dict) else None,
        "ts": ts,
        "mode": mode,
    }).encode("utf-8")

    def _deliver(target: tuple[str, int]) -> tuple[bool, dict[str, Any]]:
        ip, port = target
        try:
            with socket.create_connection((ip, port), timeout=4.0) as sock:
                sock.settimeout(4.0)
                send_frame(sock, FT_CHAT, frame_payload)
                ft, ack_raw = recv_frame(sock)
                if ft == FT_ACK:
                    ack = json.loads(ack_raw.decode("utf-8"))
                    if ack.get("ok"):
                        return True, {"ip": ip, "port": port, "hostname": str(ack.get("receiver_name") or ip)}
                    return False, {"ip": ip, "port": port, "error": str(ack.get("error") or "Rejected")}
                return False, {"ip": ip, "port": port, "error": "Unexpected response"}
        except Exception as exc:  # noqa: BLE001
            return False, {"ip": ip, "port": port, "error": str(exc)}

    delivered: list[dict[str, Any]] = []
    failed: list[dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(uniq))) as pool:
        for ok, info in pool.map(_deliver, uniq):
            if ok:
                delivered.append(info)
            else:
                failed.append(info)

    entry = {
        "id": msg_id,
        "kind": "voice" if clean_voice else "text",
        "direction": "out",
        "peer": ", ".join(ip for ip, _ in uniq),
        "sender_name": sender_name,
        "text": clean_text,
        "voice_b64": clean_voice,
        "voice_mime": voice_mime if clean_voice else "",
        "voice_sec": float(voice_sec) if clean_voice else 0.0,
        "reply_to": reply_to if isinstance(reply_to, dict) else None,
        "ts": ts,
        "mode": mode,
        "targets": [{"ip": ip, "port": port} for ip, port in uniq],
        "delivered": delivered,
        "failed": failed,
        "ok": bool(delivered),
    }
    append_message(msg_file, entry)
    return entry


def send_chat_control(
    targets: list[tuple[str, int]],
    action: str,
    target_id: str,
    text: str = "",
) -> None:
    """Best-effort broadcast of edit/delete control frames over FT_CHAT."""
    if not targets or action not in ("edit", "delete") or not target_id:
        return
    frame_payload = json.dumps({
        "action": action,
        "target_id": target_id,
        "text": text,
    }).encode("utf-8")

    def _send(t: tuple[str, int]) -> None:
        try:
            with socket.create_connection((t[0], int(t[1])), timeout=2.5) as sock:
                sock.settimeout(2.5)
                send_frame(sock, FT_CHAT, frame_payload)
                recv_frame(sock)
        except Exception:  # noqa: BLE001
            pass

    with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(targets))) as pool:
        list(pool.map(_send, targets))


def send_path_multi(
    targets: list[tuple[str, int]],
    source_path: Path,
    history_file: Path,
    compress: bool = False,
    mode: str = "lan",
    progress_detail_cb: Callable[[dict[str, Any]], None] | None = None,
    sender_name: str = "",
) -> dict[str, Any]:
    """Send a file or folder to 1 or more devices in parallel with aggregated + per-device progress."""
    uniq: list[tuple[str, int]] = []
    seen: set[tuple[str, int]] = set()
    for ip, port in targets:
        k = (ip.strip(), int(port))
        if k[0] and k not in seen:
            seen.add(k)
            uniq.append(k)
    if not uniq:
        raise ValueError("No target devices selected")

    if len(uniq) == 1:
        ip, port = uniq[0]

        def _single_cb(info: dict[str, Any]) -> None:
            if not progress_detail_cb:
                return
            enriched = dict(info)
            enriched["peers"] = [{
                "ip": ip,
                "port": port,
                "stage": info.get("stage", "transferring"),
                "percent": float(info.get("percent", 0.0)),
                "mbps": float(info.get("mbps", 0.0)),
                "sent_bytes": int(info.get("sent_bytes", 0)),
                "total_bytes": int(info.get("total_bytes", 1)),
                "synced": bool(info.get("synced", False)),
                "ok": True,
                "error": "",
            }]
            progress_detail_cb(enriched)

        res = send_path(
            ip, source_path, history_file, port=port,
            compress=compress, mode=mode, progress_detail_cb=_single_cb,
            sender_name=sender_name,
        )
        res["all_ok"] = True
        res["succeeded"] = [f"{ip}:{port}"]
        res["failed"] = []
        res["peers"] = [{
            "ip": ip, "port": port, "stage": "complete", "percent": 100.0,
            "mbps": res["mbps"], "ok": True, "error": "", "synced": True,
        }]
        return res

    # Multi-device parallel transfer
    resolved = source_path.resolve()
    if not resolved.exists():
        raise FileNotFoundError(resolved)

    t0 = time.perf_counter()
    agg_lock = threading.Lock()
    peers_map: dict[str, dict[str, Any]] = {
        f"{ip}:{port}": {
            "ip": ip, "port": port, "stage": "connecting", "percent": 0.0,
            "mbps": 0.0, "sent_bytes": 0, "total_bytes": 1, "synced": False, "ok": True, "error": "",
        }
        for ip, port in uniq
    }

    def _emit_agg(stage_override: str | None = None) -> None:
        if not progress_detail_cb:
            return
        with agg_lock:
            plist = [dict(v) for v in peers_map.values()]
        total_b = sum(max(1, int(p.get("total_bytes", 1))) for p in plist)
        sent_b = sum(int(p.get("sent_bytes", 0)) for p in plist)
        rem_b = max(0, total_b - sent_b)
        pct = round(sum(float(p.get("percent", 0.0)) for p in plist) / max(1, len(plist)), 1)
        mbps_sum = round(sum(float(p.get("mbps", 0.0)) for p in plist if p.get("stage") != "error"), 2)
        eta_max = max((int(p.get("eta_s", 0)) for p in plist if p.get("stage") not in ("complete", "error")), default=0)
        done_files = sum(int(p.get("files_done", 0)) for p in plist)
        tot_files = sum(int(p.get("total_files", 0)) for p in plist)
        any_synced = any(bool(p.get("synced")) for p in plist)
        if stage_override:
            stage = stage_override
        elif all(p.get("stage") in ("complete", "error") for p in plist):
            stage = "complete" if any(p.get("ok") for p in plist) else "error"
        else:
            stage = "transferring"
        progress_detail_cb({
            "stage": stage,
            "file": f"{resolved.name} ({len(uniq)} devices)",
            "sent_bytes": sent_b,
            "total_bytes": total_b,
            "remaining_bytes": rem_b,
            "percent": pct,
            "mbps": mbps_sum,
            "eta_s": eta_max,
            "files_done": done_files,
            "total_files": tot_files,
            "synced": any_synced,
            "peers": plist,
        })

    def _send_one(target: tuple[str, int]) -> tuple[str, dict[str, Any] | None, str]:
        ip, port = target
        key = f"{ip}:{port}"

        def _peer_cb(info: dict[str, Any]) -> None:
            with agg_lock:
                peers_map[key].update({
                    "stage": info.get("stage", "transferring"),
                    "percent": float(info.get("percent", 0.0)),
                    "mbps": float(info.get("mbps", 0.0)),
                    "sent_bytes": int(info.get("sent_bytes", 0)),
                    "total_bytes": int(info.get("total_bytes", 1)),
                    "eta_s": int(info.get("eta_s", 0)),
                    "files_done": int(info.get("files_done", 0)),
                    "total_files": int(info.get("total_files", 0)),
                    "synced": bool(info.get("synced", False)),
                })
            _emit_agg()

        try:
            res = send_path(
                ip, resolved, history_file, port=port,
                compress=compress, mode=mode, progress_detail_cb=_peer_cb,
                sender_name=sender_name,
            )
            with agg_lock:
                peers_map[key].update({
                    "stage": "complete",
                    "percent": 100.0,
                    "mbps": float(res["mbps"]),
                    "sent_bytes": int(res["total_bytes"]),
                    "total_bytes": max(1, int(res["total_bytes"])),
                    "eta_s": 0,
                    "files_done": int(res["files"]),
                    "total_files": int(res["files"]),
                    "synced": True,
                    "ok": True,
                    "error": "",
                })
            _emit_agg()
            return key, res, ""
        except Exception as exc:  # noqa: BLE001
            with agg_lock:
                peers_map[key].update({
                    "stage": "error",
                    "ok": False,
                    "error": str(exc),
                })
            _emit_agg()
            return key, None, str(exc)

    succeeded: list[str] = []
    failed: list[dict[str, str]] = []
    sample_res: dict[str, Any] | None = None
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(8, len(uniq))) as pool:
        for key, res, err in pool.map(_send_one, uniq):
            if res is not None:
                succeeded.append(key)
                if sample_res is None:
                    sample_res = res
            else:
                failed.append({"target": key, "error": err})

    if not succeeded:
        errs = "; ".join(f"{f['target']}: {f['error']}" for f in failed)
        raise RuntimeError(f"All transfers failed ({errs})")

    dt = max(1e-3, time.perf_counter() - t0)
    assert sample_res is not None
    per_peer_bytes = int(sample_res["total_bytes"])
    total_delivered_bytes = per_peer_bytes * len(succeeded)
    agg_mbps = round((total_delivered_bytes / (1024 * 1024)) / dt, 2)
    return {
        "ok": True,
        "all_ok": len(failed) == 0,
        "item": sample_res["item"],
        "files": sample_res["files"],
        "total_bytes": total_delivered_bytes,
        "mbps": agg_mbps,
        "elapsed_s": round(dt, 2),
        "succeeded": succeeded,
        "failed": failed,
        "peers": [dict(v) for v in peers_map.values()],
    }
