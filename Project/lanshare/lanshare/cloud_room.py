"""High-speed in-memory Room & Chunked File Transfer engine for Cloud/Vercel & Mobile Web."""

from __future__ import annotations

import os
import random
import string
import threading
import time
import uuid
from collections import deque
from typing import Any

# Keep memory bounded on serverless / multi-user instances
MAX_FILE_BYTES = int(os.environ.get("LANSHARE_MAX_FILE_BYTES", str(100 * 1024 * 1024)))  # 100 MB
MAX_TOTAL_MEM_BYTES = int(os.environ.get("LANSHARE_MAX_MEM_BYTES", str(256 * 1024 * 1024)))  # 256 MB
ROOM_TTL_SECONDS = 3600.0
PEER_STALE_SECONDS = 25.0


def _gen_room_code(length: int = 6) -> str:
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    return "".join(random.choice(alphabet) for _ in range(length))


class InMemoryCloudHub:
    """Thread-safe in-memory hub for multi-user rooms, real-time chat, and parallel chunked file relay."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._rooms: dict[str, dict[str, Any]] = {}
        self._files: dict[str, dict[str, Any]] = {}
        self._total_file_bytes = 0

    def _prune_locked(self) -> None:
        now = time.time()
        # Expire old files first if TTL passed or memory pressure
        expired_files = [
            fid for fid, f in self._files.items()
            if now - f["updated_at"] > ROOM_TTL_SECONDS
        ]
        for fid in expired_files:
            self._remove_file_locked(fid)

        while self._total_file_bytes > MAX_TOTAL_MEM_BYTES and self._files:
            oldest_fid = min(self._files, key=lambda k: self._files[k]["updated_at"])
            self._remove_file_locked(oldest_fid)

        expired_rooms = [
            rc for rc, r in self._rooms.items()
            if now - r["updated_at"] > ROOM_TTL_SECONDS
        ]
        for rc in expired_rooms:
            self._rooms.pop(rc, None)

    def _remove_file_locked(self, file_id: str) -> None:
        info = self._files.pop(file_id, None)
        if info:
            self._total_file_bytes = max(0, self._total_file_bytes - info.get("stored_bytes", 0))

    def _get_or_create_room_locked(self, room_code: str) -> dict[str, Any]:
        code = (room_code or "").strip().upper()[:12] or _gen_room_code()
        if code not in self._rooms:
            self._rooms[code] = {
                "code": code,
                "peers": {},
                "messages": deque(maxlen=200),
                "updated_at": time.time(),
            }
        room = self._rooms[code]
        room["updated_at"] = time.time()
        return room

    def join_room(
        self,
        room_code: str = "",
        client_id: str = "",
        display_name: str = "Device",
        device_type: str = "desktop",
    ) -> dict[str, Any]:
        with self._lock:
            self._prune_locked()
            room = self._get_or_create_room_locked(room_code)
            cid = (client_id or "").strip() or uuid.uuid4().hex[:12]
            clean_name = (display_name or "Device").strip()[:40] or "Device"
            now = time.time()
            room["peers"][cid] = {
                "ip": cid,
                "port": 0,
                "hostname": clean_name,
                "remote_name": clean_name,
                "device_type": device_type if device_type in ("mobile", "desktop") else "desktop",
                "transport": "cloud",
                "online": True,
                "last_seen": time.strftime("%H:%M"),
                "last_seen_ts": now,
            }
            return {"room": room["code"], "client_id": cid, "display_name": clean_name}

    def rename_peer(self, room_code: str, client_id: str, display_name: str) -> bool:
        clean = (display_name or "").strip()[:40]
        if not clean or not client_id:
            return False
        with self._lock:
            room = self._get_or_create_room_locked(room_code)
            peer = room["peers"].get(client_id)
            if peer is None:
                peer = {"ip": client_id, "port": 0, "transport": "cloud", "device_type": "desktop"}
            peer["hostname"] = clean
            peer["remote_name"] = clean
            peer["online"] = True
            peer["last_seen"] = time.strftime("%H:%M")
            peer["last_seen_ts"] = time.time()
            room["peers"][client_id] = peer
            return True

    def heartbeat(self, room_code: str, client_id: str, display_name: str = "", device_type: str = "") -> None:
        if not room_code or not client_id:
            return
        with self._lock:
            room = self._get_or_create_room_locked(room_code)
            now = time.time()
            peer = room["peers"].get(client_id, {
                "ip": client_id,
                "port": 0,
                "hostname": display_name or "Device",
                "remote_name": display_name or "Device",
                "device_type": device_type or "desktop",
                "transport": "cloud",
            })
            if display_name:
                clean = display_name.strip()[:40]
                peer["hostname"] = clean
                peer["remote_name"] = clean
            if device_type in ("mobile", "desktop"):
                peer["device_type"] = device_type
            peer["online"] = True
            peer["last_seen"] = time.strftime("%H:%M")
            peer["last_seen_ts"] = now
            room["peers"][client_id] = peer

    def get_room_state(self, room_code: str, client_id: str = "") -> dict[str, Any]:
        with self._lock:
            self._prune_locked()
            room = self._get_or_create_room_locked(room_code)
            now = time.time()
            peers_out = []
            for cid, p in room["peers"].items():
                is_online = (now - p.get("last_seen_ts", 0)) <= PEER_STALE_SECONDS
                peers_out.append({
                    "ip": cid,
                    "port": 0,
                    "hostname": p.get("hostname", cid),
                    "remote_name": p.get("remote_name", cid),
                    "device_type": p.get("device_type", "desktop"),
                    "transport": "cloud",
                    "online": is_online,
                    "self": cid == client_id,
                    "last_seen": p.get("last_seen", ""),
                    "archived": False,
                    "locked": False,
                })
            return {
                "room": room["code"],
                "peers": peers_out,
                "messages": list(room["messages"]),
            }

    def add_message(
        self,
        room_code: str,
        sender_id: str,
        sender_name: str,
        text: str = "",
        voice_b64: str = "",
        voice_mime: str = "audio/webm",
        voice_sec: float = 0.0,
        reply_to: dict[str, Any] | None = None,
        kind: str = "text",
        file_meta: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        with self._lock:
            room = self._get_or_create_room_locked(room_code)
            entry: dict[str, Any] = {
                "id": uuid.uuid4().hex[:12],
                "kind": kind,
                "direction": "in",
                "sender_id": sender_id,
                "peer_ip": sender_id,
                "sender_name": (sender_name or "Device").strip()[:40],
                "text": text,
                "mode": "cloud",
                "ts": time.strftime("%H:%M:%S"),
                "created_at": time.time(),
                "ok": True,
            }
            if voice_b64:
                entry["voice_b64"] = voice_b64
                entry["voice_mime"] = voice_mime
                entry["voice_sec"] = round(float(voice_sec or 0.0), 1)
            if reply_to:
                entry["reply_to"] = reply_to
            if file_meta:
                entry.update(file_meta)
            room["messages"].append(entry)
            return dict(entry)

    def edit_message(self, room_code: str, msg_id: str, new_text: str) -> bool:
        clean = (new_text or "").strip()
        if not clean or not msg_id:
            return False
        with self._lock:
            room = self._rooms.get(room_code.upper())
            if not room:
                return False
            for m in room["messages"]:
                if m.get("id") == msg_id:
                    m["text"] = clean
                    m["edited"] = True
                    return True
            return False

    def delete_message(self, room_code: str, msg_id: str) -> bool:
        if not msg_id:
            return False
        with self._lock:
            room = self._rooms.get(room_code.upper())
            if not room:
                return False
            before = len(room["messages"])
            room["messages"] = deque(
                (m for m in room["messages"] if m.get("id") != msg_id),
                maxlen=200,
            )
            return len(room["messages"]) < before

    def clear_messages(self, room_code: str) -> None:
        with self._lock:
            room = self._rooms.get(room_code.upper())
            if room:
                room["messages"].clear()

    # --- High-Speed In-Memory Chunked File Relay ---

    def init_file(
        self,
        room_code: str,
        filename: str,
        size_bytes: int,
        total_chunks: int,
        sender_id: str,
        sender_name: str,
        mime: str = "application/octet-stream",
    ) -> dict[str, Any]:
        if size_bytes < 0 or size_bytes > MAX_FILE_BYTES:
            raise ValueError(f"File exceeds {MAX_FILE_BYTES // (1024 * 1024)} MB in-memory limit.")
        if total_chunks < 1 or total_chunks > 2000:
            raise ValueError("Invalid chunk count.")
        with self._lock:
            self._prune_locked()
            fid = uuid.uuid4().hex[:16]
            now = time.time()
            self._files[fid] = {
                "id": fid,
                "room": room_code.upper(),
                "filename": os.path.basename(filename or "file.bin") or "file.bin",
                "size_bytes": int(size_bytes),
                "total_chunks": int(total_chunks),
                "mime": mime or "application/octet-stream",
                "sender_id": sender_id,
                "sender_name": sender_name,
                "chunks": {},
                "stored_bytes": 0,
                "complete": False,
                "created_at": now,
                "updated_at": now,
            }
            return {"file_id": fid, "total_chunks": total_chunks}

    def put_chunk(self, file_id: str, chunk_idx: int, data: bytes) -> dict[str, Any]:
        with self._lock:
            f = self._files.get(file_id)
            if not f:
                raise KeyError("Upload session expired or not found.")
            if chunk_idx < 0 or chunk_idx >= f["total_chunks"]:
                raise ValueError("Chunk index out of range.")
            old = f["chunks"].get(chunk_idx)
            old_len = len(old) if old is not None else 0
            delta = len(data) - old_len
            if self._total_file_bytes + delta > MAX_TOTAL_MEM_BYTES:
                self._prune_locked()
            f["chunks"][chunk_idx] = data
            f["stored_bytes"] += delta
            self._total_file_bytes += delta
            f["updated_at"] = time.time()
            received = len(f["chunks"])
            complete = received == f["total_chunks"]
            f["complete"] = complete
            return {
                "ok": True,
                "file_id": file_id,
                "received_chunks": received,
                "total_chunks": f["total_chunks"],
                "complete": complete,
                "percent": round((received / f["total_chunks"]) * 100.0, 1),
            }

    def finalize_file(self, file_id: str, reply_to: dict[str, Any] | None = None) -> dict[str, Any]:
        with self._lock:
            f = self._files.get(file_id)
            if not f:
                raise KeyError("File not found.")
            if len(f["chunks"]) != f["total_chunks"]:
                raise ValueError("Not all chunks uploaded yet.")
            f["complete"] = True
            f["updated_at"] = time.time()
            msg = self.add_message(
                room_code=f["room"],
                sender_id=f["sender_id"],
                sender_name=f["sender_name"],
                text=f"Sent {f['filename']}",
                reply_to=reply_to,
                kind="file",
                file_meta={
                    "file_id": file_id,
                    "file_name": f["filename"],
                    "file_bytes": f["stored_bytes"],
                    "total_bytes": f["stored_bytes"],
                    "download_url": f"/api/cloud/download/{file_id}",
                },
            )
            return {"ok": True, "file_id": file_id, "message": msg}

    def add_direct_file(
        self,
        room_code: str,
        filename: str,
        data: bytes,
        sender_id: str,
        sender_name: str,
        mime: str = "application/octet-stream",
        reply_to: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        import base64
        if len(data) > MAX_FILE_BYTES:
            raise ValueError(f"File exceeds {MAX_FILE_BYTES // (1024 * 1024)} MB limit.")
        with self._lock:
            self._prune_locked()
            fid = uuid.uuid4().hex[:16]
            now = time.time()
            clean_name = os.path.basename(filename or "file.bin") or "file.bin"
            self._files[fid] = {
                "id": fid,
                "room": room_code.upper(),
                "filename": clean_name,
                "size_bytes": len(data),
                "total_chunks": 1,
                "mime": mime or "application/octet-stream",
                "sender_id": sender_id,
                "sender_name": sender_name,
                "chunks": {0: data},
                "stored_bytes": len(data),
                "complete": True,
                "created_at": now,
                "updated_at": now,
            }
            self._total_file_bytes += len(data)
            meta: dict[str, Any] = {
                "file_id": fid,
                "file_name": clean_name,
                "file_bytes": len(data),
                "total_bytes": len(data),
                "file_mime": mime or "application/octet-stream",
                "download_url": f"/api/cloud/download/{fid}",
            }
            if len(data) <= 512 * 1024:
                meta["file_b64"] = base64.b64encode(data).decode("ascii")
            msg = self.add_message(
                room_code=room_code,
                sender_id=sender_id,
                sender_name=sender_name,
                text=f"Sent {clean_name}",
                reply_to=reply_to,
                kind="file",
                file_meta=meta,
            )
            return {"ok": True, "file_id": fid, "message": msg}

    def get_file(self, file_id: str) -> dict[str, Any] | None:
        with self._lock:
            f = self._files.get(file_id)
            if not f or not f.get("complete"):
                return None
            f["updated_at"] = time.time()
            return f

    # --- WebRTC Video Call & Screen Share Signaling ---

    def push_rtc_signal(
        self,
        room_code: str,
        from_id: str,
        from_name: str,
        to_id: str,
        sig_type: str,
        payload: Any = None,
    ) -> dict[str, Any]:
        with self._lock:
            room = self._get_or_create_room_locked(room_code)
            signals = room.setdefault("rtc_signals", deque(maxlen=400))
            item = {
                "id": uuid.uuid4().hex[:10],
                "from_id": from_id,
                "from_name": (from_name or "Device").strip()[:40],
                "to_id": to_id or "*",
                "type": sig_type,
                "payload": payload,
                "ts": time.time(),
            }
            signals.append(item)
            return item

    def pop_rtc_signals(self, room_code: str, client_id: str) -> list[dict[str, Any]]:
        if not room_code or not client_id:
            return []
        with self._lock:
            room = self._rooms.get(room_code.upper())
            if not room or "rtc_signals" not in room:
                return []
            now = time.time()
            keep: deque[dict[str, Any]] = deque(maxlen=400)
            out: list[dict[str, Any]] = []
            for s in room["rtc_signals"]:
                if now - s.get("ts", 0) > 60.0:
                    continue
                target = s.get("to_id", "*")
                if s.get("from_id") != client_id and target in (client_id, "*"):
                    out.append(s)
                    # Keep broadcast signals only for other peers by tracking seen_by
                    if target == "*":
                        seen = s.setdefault("_seen", set())
                        seen.add(client_id)
                        if len(seen) < max(1, len(room.get("peers", {})) - 1):
                            keep.append(s)
                else:
                    keep.append(s)
            room["rtc_signals"] = keep
            return [{k: v for k, v in item.items() if k != "_seen"} for item in out]


CLOUD_HUB = InMemoryCloudHub()
