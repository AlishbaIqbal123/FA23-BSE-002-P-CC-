"""High-speed in-memory Room & Chunked File Transfer engine for Cloud/Vercel & Mobile Web.

Supports Super Admin governance: dynamic quotas, room lock/freeze/destroy, user kick/mute/ban,
room moderator roles, official broadcasts, file moderation, storage purge, and transfer history.
"""

from __future__ import annotations

import base64
import os
import random
import threading
import time
import uuid
from collections import deque
from typing import Any

# Baseline fallbacks (overridden dynamically by SuperAdmin policies when attached)
MAX_FILE_BYTES = int(os.environ.get("LANSHARE_MAX_FILE_BYTES", str(100 * 1024 * 1024)))  # 100 MB
MAX_TOTAL_MEM_BYTES = int(os.environ.get("LANSHARE_MAX_MEM_BYTES", str(256 * 1024 * 1024)))  # 256 MB
ROOM_TTL_SECONDS = 3600.0
PEER_STALE_SECONDS = 25.0


def _gen_room_code(length: int = 6) -> str:
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    return "".join(random.choice(alphabet) for _ in range(length))


class PolicyError(ValueError):
    """Raised when an action is blocked by a Super Admin or room policy."""

    def __init__(self, message: str, status_code: int = 403) -> None:
        super().__init__(message)
        self.status_code = status_code


class InMemoryCloudHub:
    """Thread-safe in-memory hub for multi-user rooms, real-time chat, and parallel chunked file relay."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._rooms: dict[str, dict[str, Any]] = {}
        self._files: dict[str, dict[str, Any]] = {}
        self._total_file_bytes = 0
        self._msg_timestamps: dict[str, deque[float]] = {}
        self._total_messages_ever = 0
        self._total_files_ever = 0
        self._total_bytes_relayed = 0

    def _limits(self, admin_mgr=None) -> tuple[int, int, float, int, int]:
        if admin_mgr is not None:
            p = admin_mgr.get_policies()
            return (
                int(p.get("max_file_mb", 100)) * 1024 * 1024,
                int(p.get("max_total_mem_mb", 256)) * 1024 * 1024,
                float(p.get("room_ttl_minutes", 60)) * 60.0,
                int(p.get("max_peers_per_room", 50)),
                int(p.get("msg_rate_limit_per_min", 60)),
            )
        return MAX_FILE_BYTES, MAX_TOTAL_MEM_BYTES, ROOM_TTL_SECONDS, 50, 60

    def _prune_locked(self, admin_mgr=None) -> int:
        _, max_mem, ttl, _, _ = self._limits(admin_mgr)
        now = time.time()
        removed_count = 0

        expired_files = [
            fid for fid, f in self._files.items()
            if now - f["updated_at"] > ttl
        ]
        for fid in expired_files:
            self._remove_file_locked(fid)
            removed_count += 1

        while self._total_file_bytes > max_mem and self._files:
            oldest_fid = min(self._files, key=lambda k: self._files[k]["updated_at"])
            self._remove_file_locked(oldest_fid)
            removed_count += 1

        expired_rooms = [
            rc for rc, r in self._rooms.items()
            if now - r["updated_at"] > ttl and not r.get("persistent")
        ]
        for rc in expired_rooms:
            self._rooms.pop(rc, None)

        return removed_count

    def _remove_file_locked(self, file_id: str) -> bool:
        info = self._files.pop(file_id, None)
        if info:
            self._total_file_bytes = max(0, self._total_file_bytes - info.get("stored_bytes", 0))
            return True
        return False

    def _new_room_obj(self, code: str, locked: bool = False, frozen: bool = False, description: str = "", persistent: bool = False) -> dict[str, Any]:
        now = time.time()
        return {
            "code": code,
            "peers": {},
            "messages": deque(maxlen=200),
            "history": deque(maxlen=100),
            "locked": bool(locked),
            "frozen": bool(frozen),
            "description": (description or "").strip()[:160],
            "persistent": bool(persistent),
            "created_at": now,
            "created_ts": time.strftime("%Y-%m-%d %H:%M:%S"),
            "updated_at": now,
        }

    def _get_or_create_room_locked(self, room_code: str, allow_create: bool = True) -> dict[str, Any]:
        code = (room_code or "").strip().upper()[:12] or _gen_room_code()
        if code not in self._rooms:
            if not allow_create:
                raise PolicyError("Creating new rooms is currently disabled by Super Admin.", 403)
            self._rooms[code] = self._new_room_obj(code)
        room = self._rooms[code]
        room["updated_at"] = time.time()
        return room

    def join_room(
        self,
        room_code: str = "",
        client_id: str = "",
        display_name: str = "Device",
        device_type: str = "desktop",
        client_ip: str = "",
        admin_mgr=None,
        is_admin: bool = False,
    ) -> dict[str, Any]:
        with self._lock:
            self._prune_locked(admin_mgr)
            cid = (client_id or "").strip() or uuid.uuid4().hex[:12]

            if admin_mgr is not None and not is_admin:
                pol = admin_mgr.get_policies()
                if pol.get("maintenance_mode"):
                    raise PolicyError(pol.get("maintenance_message") or "Maintenance mode is active.", 503)
                ban = admin_mgr.check_banned(cid, client_ip)
                if ban:
                    raise PolicyError(f"You are banned: {ban.get('reason', 'Access denied')}", 403)

            code = (room_code or "").strip().upper()[:12] or _gen_room_code()
            exists = code in self._rooms
            if not exists and admin_mgr is not None and not is_admin:
                if not admin_mgr.get_policies().get("allow_new_rooms", True):
                    raise PolicyError("Creating new rooms is currently disabled by Super Admin.", 403)

            room = self._get_or_create_room_locked(code, allow_create=True)
            already_member = cid in room["peers"]

            if room.get("locked") and not already_member and not is_admin:
                raise PolicyError(f"Room {code} is locked by Super Admin.", 403)

            _, _, _, max_peers, _ = self._limits(admin_mgr)
            now = time.time()
            online_cnt = sum(1 for p in room["peers"].values() if (now - p.get("last_seen_ts", 0)) <= PEER_STALE_SECONDS)
            if not already_member and not is_admin and online_cnt >= max_peers:
                raise PolicyError(f"Room {code} is full (max {max_peers} active devices).", 403)

            clean_name = (display_name or "Device").strip()[:40] or "Device"
            prev_peer = room["peers"].get(cid, {})
            room["peers"][cid] = {
                "ip": cid,
                "client_ip": client_ip or prev_peer.get("client_ip", ""),
                "port": 0,
                "hostname": clean_name,
                "remote_name": clean_name,
                "device_type": device_type if device_type in ("mobile", "desktop") else "desktop",
                "role": prev_peer.get("role", "user"),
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
                peer = {"ip": client_id, "port": 0, "transport": "cloud", "device_type": "desktop", "role": "user"}
            peer["hostname"] = clean
            peer["remote_name"] = clean
            peer["online"] = True
            peer["last_seen"] = time.strftime("%H:%M")
            peer["last_seen_ts"] = time.time()
            room["peers"][client_id] = peer
            return True

    def heartbeat(
        self,
        room_code: str,
        client_id: str,
        display_name: str = "",
        device_type: str = "",
        client_ip: str = "",
        admin_mgr=None,
    ) -> dict[str, Any]:
        """Update peer liveness; returns status flags (banned/kicked/locked) instead of re-adding evicted peers."""
        if not room_code or not client_id:
            return {"ok": True}
        code = room_code.strip().upper()
        with self._lock:
            if admin_mgr is not None:
                ban = admin_mgr.check_banned(client_id, client_ip)
                if ban:
                    room = self._rooms.get(code)
                    if room:
                        room["peers"].pop(client_id, None)
                    return {"ok": False, "banned": True, "reason": ban.get("reason", "Banned by Super Admin")}
                kicked_reason = admin_mgr.consume_kicked(code, client_id)
                if kicked_reason:
                    return {"ok": False, "kicked": True, "reason": kicked_reason}

            room = self._rooms.get(code)
            if room is None:
                if admin_mgr is not None and not admin_mgr.get_policies().get("allow_new_rooms", True):
                    return {"ok": False, "room_closed": True, "reason": "Room was closed by Super Admin."}
                room = self._get_or_create_room_locked(code)

            if room.get("locked") and client_id not in room["peers"]:
                return {"ok": False, "locked": True, "reason": f"Room {code} is locked."}

            now = time.time()
            peer = room["peers"].get(client_id, {
                "ip": client_id,
                "client_ip": client_ip,
                "port": 0,
                "hostname": display_name or "Device",
                "remote_name": display_name or "Device",
                "device_type": device_type or "desktop",
                "role": "user",
                "transport": "cloud",
            })
            if client_ip and (not peer.get("client_ip") or not client_ip.startswith("127.")):
                peer["client_ip"] = client_ip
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
            return {"ok": True}

    def get_room_state(self, room_code: str, client_id: str = "", admin_mgr=None) -> dict[str, Any]:
        with self._lock:
            self._prune_locked(admin_mgr)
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
                    "role": p.get("role", "user"),
                    "muted": bool(admin_mgr and admin_mgr.is_muted(cid)),
                    "transport": "cloud",
                    "online": is_online,
                    "self": cid == client_id,
                    "last_seen": p.get("last_seen", ""),
                    "archived": False,
                    "locked": False,
                })
            return {
                "room": room["code"],
                "room_locked": bool(room.get("locked", False)),
                "room_frozen": bool(room.get("frozen", False)),
                "room_description": room.get("description", ""),
                "peers": peers_out,
                "messages": list(room["messages"]),
                "history": list(room.get("history", [])),
            }

    def _check_rate_limit_locked(self, sender_id: str, max_per_min: int) -> None:
        if not sender_id or max_per_min <= 0:
            return
        now = time.time()
        q = self._msg_timestamps.setdefault(sender_id, deque())
        while q and now - q[0] > 60.0:
            q.popleft()
        if len(q) >= max_per_min:
            raise PolicyError(f"Rate limit exceeded ({max_per_min} messages/min). Slow down.", 429)
        q.append(now)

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
        client_ip: str = "",
        admin_mgr=None,
        is_admin: bool = False,
    ) -> dict[str, Any]:
        with self._lock:
            room = self._get_or_create_room_locked(room_code)
            if not is_admin:
                if admin_mgr is not None:
                    pol = admin_mgr.get_policies()
                    if pol.get("maintenance_mode"):
                        raise PolicyError(pol.get("maintenance_message") or "Maintenance mode is active.", 503)
                    ban = admin_mgr.check_banned(sender_id, client_ip)
                    if ban:
                        raise PolicyError(f"You are banned: {ban.get('reason', 'Access denied')}", 403)
                    mute = admin_mgr.is_muted(sender_id)
                    if mute and kind != "file":
                        raise PolicyError(f"You are muted: {mute.get('reason', 'Muted by Super Admin')}", 403)
                    if voice_b64 and not pol.get("allow_voice_notes", True):
                        raise PolicyError("Voice notes are disabled by Super Admin.", 403)
                    _, _, _, _, rate_lim = self._limits(admin_mgr)
                    self._check_rate_limit_locked(sender_id, rate_lim)
                if room.get("frozen"):
                    raise PolicyError(f"Room {room['code']} is frozen (read-only) by Super Admin.", 403)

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
                "is_admin": bool(is_admin),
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
            self._total_messages_ever += 1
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

    def _record_file_history_locked(self, room: dict[str, Any], filename: str, sender_name: str, size_bytes: int) -> None:
        room.setdefault("history", deque(maxlen=100)).appendleft({
            "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
            "direction": "Relayed",
            "mode": "cloud",
            "peer": sender_name or "Device",
            "item": filename,
            "files": 1,
            "bytes": int(size_bytes),
            "mb": round(size_bytes / (1024 * 1024), 2),
            "mbps": 0.0,
            "status": "OK",
            "ok": True,
        })

    def init_file(
        self,
        room_code: str,
        filename: str,
        size_bytes: int,
        total_chunks: int,
        sender_id: str,
        sender_name: str,
        mime: str = "application/octet-stream",
        client_ip: str = "",
        admin_mgr=None,
        is_admin: bool = False,
    ) -> dict[str, Any]:
        max_file, _, _, _, _ = self._limits(admin_mgr)
        if not is_admin and admin_mgr is not None:
            pol = admin_mgr.get_policies()
            if pol.get("maintenance_mode"):
                raise PolicyError(pol.get("maintenance_message") or "Maintenance mode is active.", 503)
            if not pol.get("allow_file_uploads", True):
                raise PolicyError("File uploads are currently disabled by Super Admin.", 403)
            ban = admin_mgr.check_banned(sender_id, client_ip)
            if ban:
                raise PolicyError(f"You are banned: {ban.get('reason', 'Access denied')}", 403)
            mute = admin_mgr.is_muted(sender_id)
            if mute:
                raise PolicyError(f"You are muted: {mute.get('reason', 'Muted by Super Admin')}", 403)
        if size_bytes < 0 or size_bytes > max_file:
            raise ValueError(f"File exceeds {max_file // (1024 * 1024)} MB in-memory limit.")
        if total_chunks < 1 or total_chunks > 2000:
            raise ValueError("Invalid chunk count.")
        with self._lock:
            self._prune_locked(admin_mgr)
            room = self._get_or_create_room_locked(room_code)
            if room.get("frozen") and not is_admin:
                raise PolicyError(f"Room {room['code']} is frozen (read-only) by Super Admin.", 403)
            fid = uuid.uuid4().hex[:16]
            now = time.time()
            self._files[fid] = {
                "id": fid,
                "room": room["code"],
                "filename": os.path.basename(filename or "file.bin") or "file.bin",
                "size_bytes": int(size_bytes),
                "total_chunks": int(total_chunks),
                "mime": mime or "application/octet-stream",
                "sender_id": sender_id,
                "sender_name": sender_name,
                "client_ip": client_ip,
                "chunks": {},
                "stored_bytes": 0,
                "complete": False,
                "created_at": now,
                "created_ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                "updated_at": now,
            }
            return {"file_id": fid, "total_chunks": total_chunks}

    def put_chunk(self, file_id: str, chunk_idx: int, data: bytes, admin_mgr=None) -> dict[str, Any]:
        _, max_mem, _, _, _ = self._limits(admin_mgr)
        with self._lock:
            f = self._files.get(file_id)
            if not f:
                raise KeyError("Upload session expired or not found.")
            if chunk_idx < 0 or chunk_idx >= f["total_chunks"]:
                raise ValueError("Chunk index out of range.")
            old = f["chunks"].get(chunk_idx)
            old_len = len(old) if old is not None else 0
            delta = len(data) - old_len
            if self._total_file_bytes + delta > max_mem:
                self._prune_locked(admin_mgr)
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

    def finalize_file(self, file_id: str, reply_to: dict[str, Any] | None = None, admin_mgr=None, is_admin: bool = False) -> dict[str, Any]:
        with self._lock:
            f = self._files.get(file_id)
            if not f:
                raise KeyError("File not found.")
            if len(f["chunks"]) != f["total_chunks"]:
                raise ValueError("Not all chunks uploaded yet.")
            f["complete"] = True
            f["updated_at"] = time.time()
            self._total_files_ever += 1
            self._total_bytes_relayed += f["stored_bytes"]
            room = self._get_or_create_room_locked(f["room"])
            self._record_file_history_locked(room, f["filename"], f["sender_name"], f["stored_bytes"])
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
                    "file_mime": f.get("mime") or "application/octet-stream",
                    "download_url": f"/api/cloud/download/{file_id}",
                },
                is_admin=True,  # already policy-checked at init_file
            )
            msg["is_admin"] = bool(is_admin)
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
        client_ip: str = "",
        admin_mgr=None,
        is_admin: bool = False,
    ) -> dict[str, Any]:
        max_file, _, _, _, _ = self._limits(admin_mgr)
        if not is_admin and admin_mgr is not None:
            pol = admin_mgr.get_policies()
            if pol.get("maintenance_mode"):
                raise PolicyError(pol.get("maintenance_message") or "Maintenance mode is active.", 503)
            if not pol.get("allow_file_uploads", True):
                raise PolicyError("File uploads are currently disabled by Super Admin.", 403)
            ban = admin_mgr.check_banned(sender_id, client_ip)
            if ban:
                raise PolicyError(f"You are banned: {ban.get('reason', 'Access denied')}", 403)
            mute = admin_mgr.is_muted(sender_id)
            if mute:
                raise PolicyError(f"You are muted: {mute.get('reason', 'Muted by Super Admin')}", 403)
        if len(data) > max_file:
            raise ValueError(f"File exceeds {max_file // (1024 * 1024)} MB limit.")
        with self._lock:
            self._prune_locked(admin_mgr)
            room = self._get_or_create_room_locked(room_code)
            if room.get("frozen") and not is_admin:
                raise PolicyError(f"Room {room['code']} is frozen (read-only) by Super Admin.", 403)
            fid = uuid.uuid4().hex[:16]
            now = time.time()
            clean_name = os.path.basename(filename or "file.bin") or "file.bin"
            self._files[fid] = {
                "id": fid,
                "room": room["code"],
                "filename": clean_name,
                "size_bytes": len(data),
                "total_chunks": 1,
                "mime": mime or "application/octet-stream",
                "sender_id": sender_id,
                "sender_name": sender_name,
                "client_ip": client_ip,
                "chunks": {0: data},
                "stored_bytes": len(data),
                "complete": True,
                "created_at": now,
                "created_ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                "updated_at": now,
            }
            self._total_file_bytes += len(data)
            self._total_files_ever += 1
            self._total_bytes_relayed += len(data)
            self._record_file_history_locked(room, clean_name, sender_name, len(data))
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
                room_code=room["code"],
                sender_id=sender_id,
                sender_name=sender_name,
                text=f"Sent {clean_name}",
                reply_to=reply_to,
                kind="file",
                file_meta=meta,
                is_admin=True,
            )
            msg["is_admin"] = bool(is_admin)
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
        admin_mgr=None,
        is_admin: bool = False,
    ) -> dict[str, Any]:
        if not is_admin and admin_mgr is not None and sig_type == "offer":
            pol = admin_mgr.get_policies()
            if pol.get("maintenance_mode"):
                raise PolicyError(pol.get("maintenance_message") or "Maintenance mode is active.", 503)
            if not pol.get("allow_video_calls", True):
                raise PolicyError("Video calls & screen sharing are disabled by Super Admin.", 403)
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
                    if target == "*":
                        seen = s.setdefault("_seen", set())
                        seen.add(client_id)
                        if len(seen) < max(1, len(room.get("peers", {})) - 1):
                            keep.append(s)
                else:
                    keep.append(s)
            room["rtc_signals"] = keep
            return [{k: v for k, v in item.items() if k != "_seen"} for item in out]

    # --- Super Admin Governance & Telemetry APIs ---

    def create_managed_room(
        self,
        room_code: str = "",
        locked: bool = False,
        frozen: bool = False,
        description: str = "",
    ) -> dict[str, Any]:
        with self._lock:
            code = (room_code or "").strip().upper()[:12] or _gen_room_code()
            if code in self._rooms:
                r = self._rooms[code]
                r["locked"] = bool(locked)
                r["frozen"] = bool(frozen)
                if description:
                    r["description"] = description.strip()[:160]
                r["persistent"] = True
                r["updated_at"] = time.time()
            else:
                self._rooms[code] = self._new_room_obj(
                    code, locked=locked, frozen=frozen, description=description, persistent=True,
                )
            return self._summarize_room_locked(self._rooms[code])

    def set_room_flags(
        self,
        room_code: str,
        locked: bool | None = None,
        frozen: bool | None = None,
        description: str | None = None,
    ) -> dict[str, Any] | None:
        code = (room_code or "").strip().upper()
        with self._lock:
            r = self._rooms.get(code)
            if not r:
                return None
            if locked is not None:
                r["locked"] = bool(locked)
            if frozen is not None:
                r["frozen"] = bool(frozen)
            if description is not None:
                r["description"] = description.strip()[:160]
            r["updated_at"] = time.time()
            return self._summarize_room_locked(r)

    def delete_room(self, room_code: str, admin_mgr=None) -> dict[str, Any] | None:
        code = (room_code or "").strip().upper()
        with self._lock:
            r = self._rooms.pop(code, None)
            if not r:
                return None
            if admin_mgr is not None:
                for cid in list(r["peers"].keys()):
                    admin_mgr.mark_kicked(code, cid, "Room closed by Super Admin")
            removed_files = 0
            for fid in [k for k, f in self._files.items() if f.get("room") == code]:
                if self._remove_file_locked(fid):
                    removed_files += 1
            return {"code": code, "removed_peers": len(r["peers"]), "removed_files": removed_files}

    def kick_peer(self, room_code: str, client_id: str, reason: str = "Kicked by Super Admin", admin_mgr=None) -> bool:
        code = (room_code or "").strip().upper()
        cid = (client_id or "").strip()
        if not code or not cid:
            return False
        with self._lock:
            r = self._rooms.get(code)
            if not r or cid not in r["peers"]:
                return False
            r["peers"].pop(cid, None)
            if admin_mgr is not None:
                admin_mgr.mark_kicked(code, cid, reason)
            return True

    def kick_everywhere(self, client_id: str = "", client_ip: str = "", reason: str = "Banned by Super Admin", admin_mgr=None) -> int:
        removed = 0
        with self._lock:
            for code, r in self._rooms.items():
                for cid, p in list(r["peers"].items()):
                    if (client_id and cid == client_id) or (client_ip and p.get("client_ip") == client_ip):
                        r["peers"].pop(cid, None)
                        removed += 1
                        if admin_mgr is not None:
                            admin_mgr.mark_kicked(code, cid, reason)
        return removed

    def set_peer_role(self, room_code: str, client_id: str, role: str) -> bool:
        code = (room_code or "").strip().upper()
        if role not in ("user", "moderator"):
            return False
        with self._lock:
            r = self._rooms.get(code)
            if not r or client_id not in r["peers"]:
                return False
            r["peers"][client_id]["role"] = role
            return True

    def broadcast_admin_message(self, text: str, room_code: str = "") -> list[str]:
        clean = (text or "").strip()
        if not clean:
            raise ValueError("Broadcast message cannot be empty.")
        delivered_rooms: list[str] = []
        with self._lock:
            targets = [room_code.strip().upper()] if room_code.strip() else list(self._rooms.keys())
            for code in targets:
                if code not in self._rooms:
                    continue
                self.add_message(
                    room_code=code,
                    sender_id="SUPER_ADMIN",
                    sender_name="Super Admin",
                    text=clean,
                    kind="admin_notice",
                    is_admin=True,
                )
                delivered_rooms.append(code)
        return delivered_rooms

    def delete_file(self, file_id: str) -> dict[str, Any] | None:
        with self._lock:
            info = self._files.get(file_id)
            if not info:
                return None
            room_code = info.get("room", "")
            filename = info.get("filename", "")
            freed = info.get("stored_bytes", 0)
            self._remove_file_locked(file_id)
            r = self._rooms.get(room_code)
            if r:
                r["messages"] = deque(
                    (m for m in r["messages"] if m.get("file_id") != file_id),
                    maxlen=200,
                )
            return {"file_id": file_id, "room": room_code, "filename": filename, "freed_bytes": freed}

    def purge_files(self, room_code: str = "", expired_only: bool = False, admin_mgr=None) -> dict[str, Any]:
        with self._lock:
            before_bytes = self._total_file_bytes
            if expired_only:
                count = self._prune_locked(admin_mgr)
                return {"removed_files": count, "freed_bytes": max(0, before_bytes - self._total_file_bytes)}
            code = (room_code or "").strip().upper()
            fids = [
                fid for fid, f in self._files.items()
                if not code or f.get("room") == code
            ]
            for fid in fids:
                self._remove_file_locked(fid)
            return {"removed_files": len(fids), "freed_bytes": max(0, before_bytes - self._total_file_bytes)}

    def _summarize_room_locked(self, r: dict[str, Any]) -> dict[str, Any]:
        now = time.time()
        code = r["code"]
        peers = r.get("peers", {})
        online_peers = sum(1 for p in peers.values() if (now - p.get("last_seen_ts", 0)) <= PEER_STALE_SECONDS)
        room_files = [f for f in self._files.values() if f.get("room") == code]
        mem_bytes = sum(f.get("stored_bytes", 0) for f in room_files)
        return {
            "code": code,
            "description": r.get("description", ""),
            "locked": bool(r.get("locked", False)),
            "frozen": bool(r.get("frozen", False)),
            "persistent": bool(r.get("persistent", False)),
            "peer_count": len(peers),
            "online_peers": online_peers,
            "message_count": len(r.get("messages", [])),
            "file_count": len(room_files),
            "memory_bytes": mem_bytes,
            "created_ts": r.get("created_ts", ""),
            "updated_at": r.get("updated_at", 0.0),
        }

    def list_all_rooms(self, admin_mgr=None) -> list[dict[str, Any]]:
        with self._lock:
            self._prune_locked(admin_mgr)
            rooms = [self._summarize_room_locked(r) for r in self._rooms.values()]
            return sorted(rooms, key=lambda x: x["updated_at"], reverse=True)

    def get_room_detail(self, room_code: str, admin_mgr=None) -> dict[str, Any] | None:
        code = (room_code or "").strip().upper()
        with self._lock:
            r = self._rooms.get(code)
            if not r:
                return None
            now = time.time()
            peers = []
            for cid, p in r["peers"].items():
                peers.append({
                    "client_id": cid,
                    "hostname": p.get("hostname", cid),
                    "client_ip": p.get("client_ip", ""),
                    "device_type": p.get("device_type", "desktop"),
                    "role": p.get("role", "user"),
                    "online": (now - p.get("last_seen_ts", 0)) <= PEER_STALE_SECONDS,
                    "muted": bool(admin_mgr and admin_mgr.is_muted(cid)),
                    "last_seen": p.get("last_seen", ""),
                })
            files = [
                {
                    "id": f["id"],
                    "filename": f["filename"],
                    "size_bytes": f["stored_bytes"],
                    "mime": f["mime"],
                    "sender_id": f["sender_id"],
                    "sender_name": f["sender_name"],
                    "created_ts": f.get("created_ts", ""),
                    "download_url": f"/api/cloud/download/{f['id']}",
                }
                for f in self._files.values()
                if f.get("room") == code
            ]
            return {
                **self._summarize_room_locked(r),
                "peers": peers,
                "messages": list(r["messages"]),
                "files": files,
            }

    def list_all_users(self, admin_mgr=None) -> list[dict[str, Any]]:
        with self._lock:
            self._prune_locked(admin_mgr)
            now = time.time()
            users: list[dict[str, Any]] = []
            for code, r in self._rooms.items():
                for cid, p in r["peers"].items():
                    users.append({
                        "room": code,
                        "client_id": cid,
                        "hostname": p.get("hostname", cid),
                        "client_ip": p.get("client_ip", ""),
                        "device_type": p.get("device_type", "desktop"),
                        "role": p.get("role", "user"),
                        "online": (now - p.get("last_seen_ts", 0)) <= PEER_STALE_SECONDS,
                        "muted": bool(admin_mgr and admin_mgr.is_muted(cid)),
                        "last_seen": p.get("last_seen", ""),
                        "last_seen_ts": p.get("last_seen_ts", 0.0),
                    })
            return sorted(users, key=lambda u: (not u["online"], -u["last_seen_ts"]))

    def list_all_files(self, admin_mgr=None) -> list[dict[str, Any]]:
        with self._lock:
            self._prune_locked(admin_mgr)
            files = [
                {
                    "id": f["id"],
                    "room": f["room"],
                    "filename": f["filename"],
                    "size_bytes": f["stored_bytes"],
                    "mime": f["mime"],
                    "sender_id": f["sender_id"],
                    "sender_name": f["sender_name"],
                    "client_ip": f.get("client_ip", ""),
                    "complete": bool(f.get("complete")),
                    "created_ts": f.get("created_ts", ""),
                    "updated_at": f.get("updated_at", 0.0),
                    "download_url": f"/api/cloud/download/{f['id']}",
                }
                for f in self._files.values()
            ]
            return sorted(files, key=lambda x: x["updated_at"], reverse=True)

    def get_metrics(self, admin_mgr=None) -> dict[str, Any]:
        with self._lock:
            self._prune_locked(admin_mgr)
            now = time.time()
            _, max_mem, _, _, _ = self._limits(admin_mgr)
            total_peers = 0
            online_peers = 0
            total_msgs = 0
            locked_rooms = 0
            frozen_rooms = 0
            rtc_signals = 0
            for r in self._rooms.values():
                peers = r.get("peers", {})
                total_peers += len(peers)
                online_peers += sum(1 for p in peers.values() if (now - p.get("last_seen_ts", 0)) <= PEER_STALE_SECONDS)
                total_msgs += len(r.get("messages", []))
                if r.get("locked"):
                    locked_rooms += 1
                if r.get("frozen"):
                    frozen_rooms += 1
                rtc_signals += len(r.get("rtc_signals", []))
            return {
                "room_count": len(self._rooms),
                "locked_rooms": locked_rooms,
                "frozen_rooms": frozen_rooms,
                "total_peers": total_peers,
                "online_peers": online_peers,
                "active_messages": total_msgs,
                "total_messages_ever": self._total_messages_ever,
                "active_files": len(self._files),
                "total_files_ever": self._total_files_ever,
                "stored_bytes": self._total_file_bytes,
                "max_mem_bytes": max_mem,
                "mem_percent": round((self._total_file_bytes / max(1, max_mem)) * 100.0, 1),
                "total_bytes_relayed": self._total_bytes_relayed,
                "active_rtc_signals": rtc_signals,
            }


CLOUD_HUB = InMemoryCloudHub()
