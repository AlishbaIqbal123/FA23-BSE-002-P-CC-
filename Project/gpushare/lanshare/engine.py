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

from shared.netinfo import ip_for_peer, primary_lan_ip
from .protocol import (
    CHUNK_SIZE, FT_ACK, FT_BATCH_END, FT_FILE_DATA, FT_FILE_END, FT_FILE_HDR, FT_META,
    LANSHARE_TCP_PORT, LANSHARE_UDP_PORT, PeerDiscoveryResponder,
    recv_frame, safe_rel_path, send_frame, sha256_file,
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
        self.running = False
        self.progress: dict[str, Any] = {"active": False, "file": "", "received_bytes": 0, "total_bytes": 0, "mbps": 0.0}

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

        cached_link_ip = primary_lan_ip()
        self._discovery = PeerDiscoveryResponder(
            lambda peer: {"hostname": socket.gethostname(), "ip": ip_for_peer(peer) or cached_link_ip, "port": self.tcp_port},
            port=self.udp_port,
        )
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
        saved_count = 0
        total_bytes_received = 0
        root_name = "transfer"
        compressed = False
        try:
            with conn:
                ft, payload = recv_frame(conn)
                if ft != FT_META:
                    raise ValueError("Expected FT_META")
                meta = json.loads(payload.decode("utf-8"))
                root_name = meta.get("root_name", "transfer")
                compressed = bool(meta.get("compressed", False))
                expected_total = int(meta.get("total_bytes", 0))
                self.progress = {"active": True, "file": root_name, "received_bytes": 0, "total_bytes": expected_total, "mbps": 0.0}

                cur_file = None
                cur_tmp: Path | None = None
                cur_dst: Path | None = None
                cur_hash = None
                cur_expected_sha = ""
                cur_expected_size = 0
                cur_written = 0

                while True:
                    ft, payload = recv_frame(conn)
                    if ft == FT_FILE_HDR:
                        hdr = json.loads(payload.decode("utf-8"))
                        rel = safe_rel_path(hdr["rel_path"])
                        cur_dst = (self.save_dir / rel) if not compressed else (Path(tempfile.gettempdir()) / f"lanshare_{os.getpid()}_{rel.name}")
                        cur_dst.parent.mkdir(parents=True, exist_ok=True)
                        cur_tmp = cur_dst.with_suffix(cur_dst.suffix + ".part")
                        cur_file = cur_tmp.open("wb")
                        cur_hash = hashlib.sha256()
                        cur_expected_sha = hdr["sha256"]
                        cur_expected_size = int(hdr["size"])
                        cur_written = 0
                        self.progress["file"] = str(rel)
                    elif ft == FT_FILE_DATA:
                        if cur_file is None:
                            raise ValueError("Unexpected FT_FILE_DATA")
                        cur_file.write(payload)
                        cur_hash.update(payload)
                        cur_written += len(payload)
                        total_bytes_received += len(payload)
                        dt = max(1e-3, time.perf_counter() - t0)
                        self.progress["received_bytes"] = total_bytes_received
                        self.progress["mbps"] = round((total_bytes_received / (1024 * 1024)) / dt, 2)
                    elif ft == FT_FILE_END:
                        if cur_file is not None and cur_tmp is not None and cur_dst is not None:
                            cur_file.close()
                            cur_file = None
                            if cur_written != cur_expected_size or cur_hash.hexdigest() != cur_expected_sha:
                                cur_tmp.unlink(missing_ok=True)
                                raise ValueError(f"Integrity mismatch on {cur_dst.name}")
                            cur_tmp.replace(cur_dst)
                            if compressed and cur_dst.suffix.lower() == ".zip":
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
                    elif ft == FT_BATCH_END:
                        break

                dt = max(1e-3, time.perf_counter() - t0)
                mbps = round((total_bytes_received / (1024 * 1024)) / dt, 2)
                send_frame(conn, FT_ACK, json.dumps({
                    "ok": True, "saved_count": saved_count, "total_bytes": total_bytes_received, "mbps": mbps,
                }).encode("utf-8"))
                append_history(self.history_file, {
                    "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                    "direction": "Received",
                    "peer": addr[0],
                    "item": root_name,
                    "files": saved_count,
                    "bytes": total_bytes_received,
                    "mbps": mbps,
                    "status": "OK",
                })
        except Exception as exc:  # noqa: BLE001
            try:
                send_frame(conn, FT_ACK, json.dumps({"ok": False, "error": str(exc)}).encode("utf-8"))
            except Exception:  # noqa: BLE001
                pass
            append_history(self.history_file, {
                "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                "direction": "Received",
                "peer": addr[0],
                "item": root_name,
                "files": saved_count,
                "bytes": total_bytes_received,
                "mbps": 0.0,
                "status": f"ERROR: {exc}",
            })
        finally:
            self.progress["active"] = False


def send_path(
    target_ip: str,
    source_path: Path,
    history_file: Path,
    port: int = LANSHARE_TCP_PORT,
    compress: bool = False,
    progress_cb: Callable[[int, int, float, str], None] | None = None,
) -> dict[str, Any]:
    """Send a single file or an entire folder over a direct TCP socket."""
    source_path = source_path.resolve()
    if not source_path.exists():
        raise FileNotFoundError(source_path)

    tmp_zip: Path | None = None
    files_to_send: list[tuple[Path, str]] = []

    if source_path.is_file():
        files_to_send = [(source_path, source_path.name)]
        root_name = source_path.name
        compress = False
    else:
        root_name = source_path.name
        if compress:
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
    t0 = time.perf_counter()
    sent_bytes = 0

    try:
        with socket.create_connection((target_ip, port), timeout=15.0) as sock:
            meta = {"root_name": root_name, "compressed": compress, "total_bytes": total_bytes, "file_count": len(files_to_send)}
            send_frame(sock, FT_META, json.dumps(meta).encode("utf-8"))

            for full, rel in files_to_send:
                size = full.stat().st_size
                digest = sha256_file(full)
                send_frame(sock, FT_FILE_HDR, json.dumps({"rel_path": rel, "size": size, "sha256": digest}).encode("utf-8"))
                with full.open("rb") as f:
                    while chunk := f.read(CHUNK_SIZE):
                        send_frame(sock, FT_FILE_DATA, chunk)
                        sent_bytes += len(chunk)
                        if progress_cb:
                            dt = max(1e-3, time.perf_counter() - t0)
                            progress_cb(sent_bytes, max(1, total_bytes), (sent_bytes / (1024 * 1024)) / dt, rel)
                send_frame(sock, FT_FILE_END, b"")

            send_frame(sock, FT_BATCH_END, b"")
            ft, ack_raw = recv_frame(sock)
            if ft != FT_ACK:
                raise RuntimeError("Missing transfer ACK")
            ack = json.loads(ack_raw.decode("utf-8"))
            if not ack.get("ok"):
                raise RuntimeError(ack.get("error", "Receiver error"))

        dt = max(1e-3, time.perf_counter() - t0)
        mbps = round((total_bytes / (1024 * 1024)) / dt, 2)
        append_history(history_file, {
            "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
            "direction": "Sent",
            "peer": target_ip,
            "item": root_name,
            "files": ack.get("saved_count", len(files_to_send)),
            "bytes": total_bytes,
            "mbps": mbps,
            "status": "OK",
        })
        return {"ok": True, "item": root_name, "files": ack.get("saved_count", len(files_to_send)),
                "total_bytes": total_bytes, "mbps": mbps, "elapsed_s": round(dt, 2)}
    finally:
        if tmp_zip:
            tmp_zip.unlink(missing_ok=True)
