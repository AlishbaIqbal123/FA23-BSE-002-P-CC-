"""TCP socket Sender and Receiver engines for LANShare with history logging & zip compression."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import socket
import tempfile
import threading
import time
import zipfile
from pathlib import Path
from typing import Any, Callable

from shared.netinfo import ip_for_peer, network_modes_status, primary_lan_ip
from .protocol import (
    CHUNK_SIZE, FT_ACK, FT_BATCH_END, FT_FILE_DATA, FT_FILE_END, FT_FILE_HDR, FT_META, FT_PING, FT_PROGRESS,
    LANSHARE_TCP_PORT, LANSHARE_UDP_PORT, PeerDiscoveryResponder,
    recv_frame, recv_initial_frame, safe_rel_path, send_frame, sha256_file,
)


def append_history(history_file: Path, entry: dict[str, Any]) -> None:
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
    if not history_file.exists():
        return []
    try:
        return json.loads(history_file.read_text(encoding="utf-8"))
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
    ) -> None:
        self.save_dir = save_dir
        self.history_file = history_file
        self.tcp_port = tcp_port
        self.udp_port = udp_port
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
                "hostname": hostname,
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
                        cur_dst = (self.save_dir / rel) if not compressed else (Path(tempfile.gettempdir()) / f"lanshare_{os.getpid()}_{rel.name}")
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
                                cur_dst.unlink(missing_ok=True)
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
        files_to_send = [(source_path, source_path.name)]
        root_name = source_path.name
        compress = False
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
            tmp_zip = Path(tempfile.gettempdir()) / f"lanshare_send_{os.getpid()}_{root_name}.zip"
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
