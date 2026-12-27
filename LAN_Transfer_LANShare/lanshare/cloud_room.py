"""High-speed in-memory Room, Isolated 1-to-1 DM, WhatsApp Groups & E2EE Chunked File Relay.

Architecture:
- Room code (e.g. WIFI-xxxx or custom invite code) acts as a device discovery network.
- 1-to-1 Direct Messages are isolated in `dm_threads["dm:<min_id>:<max_id>"]` and strictly
  delivered ONLY to the two participants (never leaked to the rest of the Wi-Fi room).
- WhatsApp-style Groups live in `groups["grp_<id>"]` with admin/member roles, settings,
  per-member wrapped E2EE group keys (`member_keys`), and key rotation on member removal.
- E2EE payloads (`e2ee` dict with AES-256-GCM ciphertext & IV) are stored opaquely without
  plaintext on the server.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import mimetypes
import os
import random
import re
import secrets
import tempfile
import threading
import time
import uuid
from collections import deque
from typing import Any

from lanshare.neon_store import NeonPostgresStore, get_shared_pg_store

# Baseline fallbacks (overridden dynamically by SuperAdmin policies when attached)
MAX_FILE_BYTES = int(os.environ.get("LANSHARE_MAX_FILE_BYTES", str(100 * 1024 * 1024)))  # 100 MB
MAX_TOTAL_MEM_BYTES = int(os.environ.get("LANSHARE_MAX_MEM_BYTES", str(256 * 1024 * 1024)))  # 256 MB
ROOM_TTL_SECONDS = 3600.0
PEER_STALE_SECONDS = 25.0
STATUS_TTL_SECONDS = 86400.0  # 24 hours (WhatsApp Status lifetime)


def sanitize_status_media_url(raw: Any) -> str:
    """Allow safe compressed image data URLs OR internal status-media endpoints for 24h photo/video Statuses."""
    s = str(raw or "").strip()
    if not s or len(s) > 700_000:
        return ""
    low = s.lower()
    if low.startswith((
        "data:image/png;base64,",
        "data:image/jpeg;base64,",
        "data:image/jpg;base64,",
        "data:image/webp;base64,",
        "data:image/gif;base64,",
    )):
        return s
    if re.match(r"^/api/cloud/status-media/[A-Za-z0-9_-]{6,32}$", s):
        return s
    return ""


def _gen_room_code(length: int = 6) -> str:
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    return "".join(random.choice(alphabet) for _ in range(length))


def sanitize_client_id(raw: Any) -> str:
    """Restrict client_id to safe identifier chars to prevent XSS/injection in inline handlers."""
    s = re.sub(r"[^A-Za-z0-9._\-]", "", str(raw or "").strip())[:40]
    return s


def ip_subnet_key(pub_ip: str, ipv4_prefix: int = 24) -> str:
    """Return ISP subnet prefix (/24 or /16 for IPv4, /56 or /48 for IPv6) so dynamic router IP rotation keeps named Wi-Fi rooms."""
    raw = (pub_ip or "").strip()
    if not raw:
        return ""
    try:
        addr = ipaddress.ip_address(raw)
        if isinstance(addr, ipaddress.IPv6Address):
            if addr.ipv4_mapped:
                return str(ipaddress.ip_network(f"{addr.ipv4_mapped}/{ipv4_prefix}", strict=False))
            v6_pfx = 56 if ipv4_prefix >= 24 else 48
            return str(ipaddress.ip_network(f"{addr}/{v6_pfx}", strict=False))
        return str(ipaddress.ip_network(f"{addr}/{ipv4_prefix}", strict=False))
    except ValueError:
        return ""


def wifi_room_for_ip(pub_ip: str) -> str:
    """Derive deterministic WIFI-XXXX room code; normalize IPv6 to /64 prefix so devices on same router match."""
    raw = (pub_ip or "").strip()
    if not raw:
        return ""
    norm = raw
    try:
        addr = ipaddress.ip_address(raw)
        if isinstance(addr, ipaddress.IPv6Address):
            if addr.ipv4_mapped:
                norm = str(addr.ipv4_mapped)
            else:
                norm = str(ipaddress.ip_network(f"{addr}/64", strict=False).network_address)
    except ValueError:
        pass
    return "WIFI-" + hashlib.sha256(norm.encode("utf-8")).hexdigest()[:4].upper()


def dm_conv_id(cid_a: str, cid_b: str) -> str:
    a, b = sorted([(cid_a or "").strip(), (cid_b or "").strip()])
    return f"dm:{a}:{b}"


def sanitize_avatar_url(raw: Any) -> str:
    """Allow safe compressed image data URLs (up to ~65 KB) or empty string."""
    s = str(raw or "").strip()
    if not s:
        return ""
    if len(s) > 90_000:
        return ""
    low = s.lower()
    if low.startswith((
        "data:image/png;base64,",
        "data:image/jpeg;base64,",
        "data:image/jpg;base64,",
        "data:image/webp;base64,",
        "data:image/gif;base64,",
    )):
        return s
    return ""


class PolicyError(ValueError):
    """Raised when an action is blocked by a Super Admin, room, or group policy."""

    def __init__(self, message: str, status_code: int = 403) -> None:
        super().__init__(message)
        self.status_code = status_code


class InMemoryCloudHub:
    """Thread-safe in-memory hub for discovery rooms, E2EE 1-to-1 DMs, Groups, and file relay."""

    def __init__(self, state_file: str | None = None, pg_store: NeonPostgresStore | None = None, use_pg: bool = False) -> None:
        self._lock = threading.RLock()
        self._state_file = (state_file or "").strip() or None
        self._pg: NeonPostgresStore | None = pg_store if pg_store is not None else (get_shared_pg_store() if use_pg else None)
        self._pg_last_sync: dict[str, float] = {}
        self._pg_all_rooms_sync = 0.0
        self._pg_statuses_sync: dict[str, float] = {}
        self._pg_hb_sync: dict[str, float] = {}
        self._wifi_resolve_cache: dict[str, tuple[float, str, str]] = {}  # pub_ip -> (mono_ts, code, display_name)
        self._rooms: dict[str, dict[str, Any]] = {}
        self._statuses: dict[str, dict[str, dict[str, Any]]] = {}
        self._meetings: dict[str, dict[str, Any]] = {}
        self._backups: dict[str, dict[str, Any]] = {}
        self._backup_failures: dict[str, deque[float]] = {}
        self._files: dict[str, dict[str, Any]] = {}
        self._total_file_bytes = 0
        self._msg_timestamps: dict[str, deque[float]] = {}
        self._total_messages_ever = 0
        self._total_files_ever = 0
        self._total_bytes_relayed = 0
        if self._state_file:
            self._load_state_locked()

    def _pg_enabled(self) -> bool:
        return bool(self._pg is not None and self._pg.enabled)

    def _sync_all_rooms_from_pg_locked(self, force: bool = False) -> None:
        """Hydrate all active rooms stored in Neon Postgres across Vercel serverless instances."""
        if not self._pg_enabled():
            return
        now = time.monotonic()
        if not force and (now - self._pg_all_rooms_sync) < 2.0:
            return
        self._pg_all_rooms_sync = now
        assert self._pg is not None
        for code in self._pg.list_room_codes(limit=150):
            self._sync_room_from_pg_locked(code, force=force)

    def _sync_room_from_pg_locked(self, room_code: str, force: bool = False) -> None:
        if not self._pg_enabled() or not room_code:
            return
        code = room_code.strip().upper()
        now = time.monotonic()
        if not force and code in self._rooms and (now - self._pg_last_sync.get(code, 0.0)) < 2.5:
            return
        self._pg_last_sync[code] = now
        assert self._pg is not None
        snap = self._pg.load_room_snapshot(code)
        if not snap:
            return
        meta = snap.get("meta") or {}
        groups_des: dict[str, Any] = {}
        for gid, g in (snap.get("groups") or {}).items():
            groups_des[gid] = {
                **g,
                "messages": deque(g.get("messages") or [], maxlen=200),
            }
        prev = self._rooms.get(code)
        self._rooms[code] = {
            "code": code,
            "peers": snap.get("peers") or {},
            "messages": deque(snap.get("messages") or [], maxlen=200),
            "dm_threads": {
                cid: deque(msgs or [], maxlen=200)
                for cid, msgs in (snap.get("dm_threads") or {}).items()
            },
            "groups": groups_des,
            "history": prev["history"] if prev else deque(maxlen=100),
            "deleted_ids": deque(snap.get("deleted_ids") or [], maxlen=300),
            "deleted_groups": deque(snap.get("deleted_groups") or [], maxlen=100),
            "locked": bool(meta.get("locked", False)),
            "frozen": bool(meta.get("frozen", False)),
            "description": meta.get("description", ""),
            "display_name": meta.get("display_name", ""),
            "subnet": meta.get("subnet", ""),
            "subnet16": meta.get("subnet16", ""),
            "persistent": bool(meta.get("persistent", False)),
            "created_at": float(meta.get("created_at", time.time())),
            "created_ts": meta.get("created_ts", ""),
            "updated_at": float(snap.get("updated_at", time.time())),
        }

    def _save_state_locked(self) -> None:
        if not self._state_file or self._pg_enabled():
            return
        try:
            rooms_ser: dict[str, Any] = {}
            for code, r in self._rooms.items():
                groups_ser: dict[str, Any] = {}
                for gid, g in r.get("groups", {}).items():
                    groups_ser[gid] = {
                        **g,
                        "messages": list(g.get("messages", [])),
                    }
                rooms_ser[code] = {
                    "code": r["code"],
                    "peers": r.get("peers", {}),
                    "messages": list(r.get("messages", [])),
                    "dm_threads": {cid: list(dq) for cid, dq in r.get("dm_threads", {}).items()},
                    "groups": groups_ser,
                    "history": list(r.get("history", [])),
                    "deleted_ids": list(r.get("deleted_ids", [])),
                    "deleted_groups": list(r.get("deleted_groups", [])),
                    "locked": bool(r.get("locked", False)),
                    "frozen": bool(r.get("frozen", False)),
                    "description": r.get("description", ""),
                    "display_name": r.get("display_name", ""),
                    "subnet": r.get("subnet", ""),
                    "persistent": bool(r.get("persistent", False)),
                    "created_at": r.get("created_at", time.time()),
                    "created_ts": r.get("created_ts", ""),
                    "updated_at": r.get("updated_at", time.time()),
                }
            payload = {
                "rooms": rooms_ser,
                "total_messages_ever": self._total_messages_ever,
                "total_files_ever": self._total_files_ever,
                "total_bytes_relayed": self._total_bytes_relayed,
            }
            parent = os.path.dirname(self._state_file)
            if parent:
                os.makedirs(parent, exist_ok=True)
            tmp_path = f"{self._state_file}.{os.getpid()}.tmp"
            with open(tmp_path, "w", encoding="utf-8") as fh:
                json.dump(payload, fh)
            os.replace(tmp_path, self._state_file)
        except Exception:  # noqa: BLE001
            pass

    def _load_state_locked(self) -> None:
        if not self._state_file or not os.path.exists(self._state_file):
            return
        try:
            with open(self._state_file, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if not isinstance(data, dict):
                return
            self._total_messages_ever = int(data.get("total_messages_ever", 0))
            self._total_files_ever = int(data.get("total_files_ever", 0))
            self._total_bytes_relayed = int(data.get("total_bytes_relayed", 0))
            for code, r in (data.get("rooms") or {}).items():
                if not isinstance(r, dict):
                    continue
                groups_des: dict[str, Any] = {}
                for gid, g in (r.get("groups") or {}).items():
                    if not isinstance(g, dict):
                        continue
                    groups_des[gid] = {
                        **g,
                        "messages": deque(g.get("messages") or [], maxlen=200),
                    }
                self._rooms[code] = {
                    "code": r.get("code", code),
                    "peers": r.get("peers") if isinstance(r.get("peers"), dict) else {},
                    "messages": deque(r.get("messages") or [], maxlen=200),
                    "dm_threads": {
                        cid: deque(msgs or [], maxlen=200)
                        for cid, msgs in (r.get("dm_threads") or {}).items()
                    },
                    "groups": groups_des,
                    "history": deque(r.get("history") or [], maxlen=100),
                    "deleted_ids": deque(r.get("deleted_ids") or [], maxlen=300),
                    "deleted_groups": deque(r.get("deleted_groups") or [], maxlen=100),
                    "locked": bool(r.get("locked", False)),
                    "frozen": bool(r.get("frozen", False)),
                    "description": r.get("description", ""),
                    "display_name": r.get("display_name", ""),
                    "subnet": r.get("subnet", ""),
                    "persistent": bool(r.get("persistent", False)),
                    "created_at": float(r.get("created_at", time.time())),
                    "created_ts": r.get("created_ts", ""),
                    "updated_at": float(r.get("updated_at", time.time())),
                }
        except Exception:  # noqa: BLE001
            pass

    def _record_deleted_id_locked(self, room: dict[str, Any], msg_id: str) -> None:
        if not msg_id:
            return
        dq = room.setdefault("deleted_ids", deque(maxlen=300))
        if msg_id not in dq:
            dq.append(msg_id)

    def _record_deleted_group_locked(self, room: dict[str, Any], group_id: str) -> None:
        if not group_id:
            return
        dq = room.setdefault("deleted_groups", deque(maxlen=100))
        if group_id not in dq:
            dq.append(group_id)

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
            if now - f["updated_at"] > (STATUS_TTL_SECONDS if f.get("is_status_media") else ttl)
        ]
        for fid in expired_files:
            self._remove_file_locked(fid)
            removed_count += 1
        if self._pg_enabled() and hasattr(self._pg, "prune_expired_files"):
            assert self._pg is not None
            self._pg.prune_expired_files(now - max(float(ttl), STATUS_TTL_SECONDS))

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

    def _new_room_obj(
        self,
        code: str,
        locked: bool = False,
        frozen: bool = False,
        description: str = "",
        persistent: bool = False,
        display_name: str = "",
    ) -> dict[str, Any]:
        now = time.time()
        return {
            "code": code,
            "peers": {},
            "messages": deque(maxlen=200),  # official admin notices / legacy room messages
            "dm_threads": {},               # conv_id -> deque(maxlen=200)
            "groups": {},                   # group_id -> group dict
            "history": deque(maxlen=100),
            "deleted_ids": deque(maxlen=300),
            "deleted_groups": deque(maxlen=100),
            "locked": bool(locked),
            "frozen": bool(frozen),
            "description": (description or "").strip()[:160],
            "display_name": (display_name or "").strip()[:48],
            "subnet": "",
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
        pub_key_jwk: dict[str, Any] | None = None,
        key_fingerprint: str = "",
        avatar_url: str | None = None,
        about: str | None = None,
        admin_mgr=None,
        is_admin: bool = False,
    ) -> dict[str, Any]:
        with self._lock:
            self._prune_locked(admin_mgr)
            cid = sanitize_client_id(client_id) or uuid.uuid4().hex[:12]

            if admin_mgr is not None and not is_admin:
                pol = admin_mgr.get_policies()
                if pol.get("maintenance_mode"):
                    raise PolicyError(pol.get("maintenance_message") or "Maintenance mode is active.", 503)
                ban = admin_mgr.check_banned(cid, client_ip)
                if ban:
                    raise PolicyError(f"You are banned: {ban.get('reason', 'Access denied')}", 403)

            code = (room_code or "").strip().upper()[:12] or _gen_room_code()
            self._sync_room_from_pg_locked(code, force=(code not in self._rooms))
            exists = code in self._rooms
            if not exists and admin_mgr is not None and not is_admin:
                if not admin_mgr.get_policies().get("allow_new_rooms", True):
                    raise PolicyError("Creating new rooms is currently disabled by Super Admin.", 403)

            room = self._get_or_create_room_locked(code, allow_create=True)
            if client_ip and code.startswith("WIFI-"):
                sub = ip_subnet_key(client_ip, 24)
                sub16 = ip_subnet_key(client_ip, 16)
                if sub:
                    room["subnet"] = sub
                if sub16:
                    room["subnet16"] = sub16
            if admin_mgr is not None:
                pol = admin_mgr.get_policies()
                org_code = str(pol.get("default_org_room") or "").strip().upper()
                org_name = str(pol.get("default_org_name") or "").strip()
                if org_code and code == org_code and org_name and not room.get("display_name"):
                    room["display_name"] = org_name
                    room["persistent"] = True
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
            clean_avatar = sanitize_avatar_url(avatar_url) if avatar_url is not None else prev_peer.get("avatar_url", "")
            clean_about = (str(about).strip()[:140] if about is not None else prev_peer.get("about", "")) or "Available on LANShare"
            room["peers"][cid] = {
                "ip": cid,
                "client_ip": client_ip or prev_peer.get("client_ip", ""),
                "port": 0,
                "hostname": clean_name,
                "remote_name": clean_name,
                "avatar_url": clean_avatar,
                "about": clean_about,
                "device_type": device_type if device_type in ("mobile", "desktop") else "desktop",
                "role": prev_peer.get("role", "user"),
                "pub_key_jwk": pub_key_jwk if isinstance(pub_key_jwk, dict) else prev_peer.get("pub_key_jwk"),
                "key_fingerprint": (key_fingerprint or "").strip()[:48] or prev_peer.get("key_fingerprint", ""),
                "transport": "cloud",
                "online": True,
                "last_seen": time.strftime("%H:%M"),
                "last_seen_ts": now,
            }
            self._save_state_locked()
            if self._pg_enabled():
                assert self._pg is not None
                self._pg.upsert_room(room)
                self._pg.upsert_peer(room["code"], cid, room["peers"][cid])
            return {
                "room": room["code"],
                "room_display_name": room.get("display_name", ""),
                "client_id": cid,
                "display_name": clean_name,
                "avatar_url": clean_avatar,
                "about": clean_about,
            }

    def set_room_display_name(self, room_code: str, display_name: str, client_ip: str = "") -> str:
        """Set a shared Wi-Fi / network display name for this room (synced to every device on the same Wi-Fi)."""
        code = (room_code or "").strip().upper()[:12]
        if not code:
            return ""
        clean = (display_name or "").strip()[:48]
        with self._lock:
            self._sync_room_from_pg_locked(code, force=(code not in self._rooms))
            room = self._get_or_create_room_locked(code)
            room["display_name"] = clean
            if clean:
                room["persistent"] = True
            if client_ip and code.startswith("WIFI-"):
                sub = ip_subnet_key(client_ip, 24)
                sub16 = ip_subnet_key(client_ip, 16)
                if sub:
                    room["subnet"] = sub
                if sub16:
                    room["subnet16"] = sub16
            room["updated_at"] = time.time()
            self._wifi_resolve_cache.clear()
            self._save_state_locked()
            if self._pg_enabled():
                assert self._pg is not None
                self._pg.upsert_room(room)
            return clean

    def update_peer_key(
        self,
        room_code: str,
        client_id: str,
        pub_key_jwk: dict[str, Any] | None,
        key_fingerprint: str = "",
    ) -> bool:
        if not room_code or not client_id or not isinstance(pub_key_jwk, dict):
            return False
        with self._lock:
            self._sync_room_from_pg_locked(room_code, force=(room_code.strip().upper() not in self._rooms))
            room = self._get_or_create_room_locked(room_code)
            peer = room["peers"].get(client_id)
            if not peer:
                return False
            peer["pub_key_jwk"] = pub_key_jwk
            if key_fingerprint:
                peer["key_fingerprint"] = key_fingerprint.strip()[:48]
            self._save_state_locked()
            if self._pg_enabled():
                assert self._pg is not None
                self._pg.upsert_peer(room["code"], client_id, peer)
            return True

    def rename_peer(
        self,
        room_code: str,
        client_id: str,
        display_name: str,
        avatar_url: str | None = None,
        about: str | None = None,
        client_ip: str = "",
        admin_mgr=None,
    ) -> bool:
        clean = (display_name or "").strip()[:40]
        cid = sanitize_client_id(client_id)
        if not clean or not cid:
            return False
        with self._lock:
            if admin_mgr is not None and admin_mgr.check_banned(cid, client_ip):
                return False
            norm_code = (room_code or "").strip().upper()[:12]
            if norm_code not in self._rooms:
                self._sync_room_from_pg_locked(norm_code, force=True)
            room = self._get_or_create_room_locked(norm_code)
            peer = room["peers"].get(cid)
            if peer is None:
                if room.get("locked"):
                    return False
                peer = {"ip": cid, "client_ip": client_ip, "port": 0, "transport": "cloud", "device_type": "desktop", "role": "user"}
            peer["hostname"] = clean
            peer["remote_name"] = clean
            if avatar_url is not None:
                peer["avatar_url"] = sanitize_avatar_url(avatar_url)
            if about is not None:
                peer["about"] = str(about).strip()[:140] or "Available on LANShare"
            peer["online"] = True
            peer["last_seen"] = time.strftime("%H:%M")
            peer["last_seen_ts"] = time.time()
            room["peers"][cid] = peer
            # Keep member display name synced inside groups
            for g in room.get("groups", {}).values():
                if cid in g["members"]:
                    g["members"][cid]["name"] = clean
                    if avatar_url is not None:
                        g["members"][cid]["avatar_url"] = peer.get("avatar_url", "")
                    if self._pg_enabled():
                        assert self._pg is not None
                        self._pg.upsert_group(g)
            self._save_state_locked()
            if self._pg_enabled():
                assert self._pg is not None
                self._pg.upsert_peer(room["code"], cid, peer)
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
                self._sync_room_from_pg_locked(code, force=True)
                room = self._rooms.get(code)
            if room is None:
                if admin_mgr is not None and not admin_mgr.get_policies().get("allow_new_rooms", True):
                    return {"ok": False, "room_closed": True, "reason": "Room was closed by Super Admin."}
                room = self._get_or_create_room_locked(code)

            if room.get("locked") and client_id not in room["peers"]:
                return {"ok": False, "locked": True, "reason": f"Room {code} is locked."}

            now = time.time()
            prev_peer = room["peers"].get(client_id)
            peer = prev_peer if prev_peer is not None else {
                "ip": client_id,
                "client_ip": client_ip,
                "port": 0,
                "hostname": display_name or "Device",
                "remote_name": display_name or "Device",
                "device_type": device_type or "desktop",
                "role": "user",
                "transport": "cloud",
            }
            changed = prev_peer is None
            if client_ip and (not peer.get("client_ip") or not client_ip.startswith("127.")):
                if peer.get("client_ip") != client_ip:
                    peer["client_ip"] = client_ip
                    changed = True
            if display_name:
                clean = display_name.strip()[:40]
                if peer.get("hostname") != clean:
                    changed = True
                peer["hostname"] = clean
                peer["remote_name"] = clean
                for g in room.get("groups", {}).values():
                    if client_id in g["members"]:
                        g["members"][client_id]["name"] = clean
            if device_type in ("mobile", "desktop"):
                if peer.get("device_type") != device_type:
                    changed = True
                peer["device_type"] = device_type
            peer["online"] = True
            peer["last_seen"] = time.strftime("%H:%M")
            peer["last_seen_ts"] = now
            room["peers"][client_id] = peer
            if self._pg_enabled():
                hb_key = f"{room['code']}:{client_id}"
                now_m = time.monotonic()
                if changed or (now_m - self._pg_hb_sync.get(hb_key, 0.0)) >= 8.0:
                    self._pg_hb_sync[hb_key] = now_m
                    assert self._pg is not None
                    self._pg.upsert_room(room)
                    self._pg.upsert_peer(room["code"], client_id, peer)
            return {"ok": True}

    def _serialize_group_for_member_locked(self, g: dict[str, Any], room: dict[str, Any], client_id: str) -> dict[str, Any]:
        now = time.time()
        members_out = []
        for mid, minfo in g["members"].items():
            p = room["peers"].get(mid, {})
            is_on = (now - p.get("last_seen_ts", 0)) <= PEER_STALE_SECONDS if p else False
            members_out.append({
                "client_id": mid,
                "name": p.get("hostname") or minfo.get("name") or mid,
                "avatar_url": p.get("avatar_url") or minfo.get("avatar_url") or "",
                "role": minfo.get("role", "member"),
                "online": is_on,
                "device_type": p.get("device_type", "desktop"),
                "pub_key_jwk": p.get("pub_key_jwk"),
                "key_fingerprint": p.get("key_fingerprint", ""),
                "joined_at": minfo.get("joined_at", ""),
            })
        my_member = g["members"].get(client_id, {})
        return {
            "id": g["id"],
            "room": g["room"],
            "name": g["name"],
            "description": g.get("description", ""),
            "created_by": g.get("created_by", ""),
            "created_ts": g.get("created_ts", ""),
            "my_role": my_member.get("role", "member"),
            "member_count": len(members_out),
            "members": members_out,
            "settings": dict(g.get("settings", {})),
            "key_version": int(g.get("key_version", 1)),
            "my_key": g.get("member_keys", {}).get(client_id),
            "messages": sorted(
                list(g.get("messages", [])),
                key=lambda m: (float(m.get("created_at", 0.0)), str(m.get("ts", "")), str(m.get("id", ""))),
            ),
        }

    def get_room_state(self, room_code: str, client_id: str = "", admin_mgr=None) -> dict[str, Any]:
        with self._lock:
            self._sync_room_from_pg_locked(room_code)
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
                    "avatar_url": p.get("avatar_url", ""),
                    "about": p.get("about") or "Available on LANShare",
                    "device_type": p.get("device_type", "desktop"),
                    "role": p.get("role", "user"),
                    "muted": bool(admin_mgr and admin_mgr.is_muted(cid)),
                    "pub_key_jwk": p.get("pub_key_jwk"),
                    "key_fingerprint": p.get("key_fingerprint", ""),
                    "transport": "cloud",
                    "online": is_online,
                    "self": cid == client_id,
                    "last_seen": p.get("last_seen", ""),
                    "archived": False,
                    "locked": False,
                })

            # Strict 1-to-1 DM isolation: ONLY return DM messages where client_id is a participant!
            # Mark fetched incoming messages as DELIVERED with exact timestamp (NOT seen — seen happens only when chat is opened).
            newly_delivered: list[dict[str, Any]] = []
            dm_messages: list[dict[str, Any]] = []
            viewer_name = (room["peers"].get(client_id) or {}).get("hostname", client_id) if client_id else ""
            now_hms = time.strftime("%H:%M:%S")
            if client_id:
                for conv_id, msgs in room.get("dm_threads", {}).items():
                    parts = conv_id.split(":", 2)
                    if len(parts) == 3 and client_id in (parts[1], parts[2]):
                        for m in msgs:
                            if m.get("sender_id") and m.get("sender_id") != client_id:
                                dlist = m.setdefault("delivered_to", [])
                                dmap = m.setdefault("delivered_at", {})
                                if client_id not in dlist:
                                    dlist.append(client_id)
                                    dmap[client_id] = {"ts": now_hms, "at": now, "name": viewer_name}
                                    newly_delivered.append(m)
                                elif client_id not in dmap:
                                    dmap[client_id] = {"ts": now_hms, "at": now, "name": viewer_name}
                                    newly_delivered.append(m)
                            dm_messages.append(m)
                dm_messages.sort(key=lambda m: (float(m.get("created_at", 0.0)), str(m.get("ts", "")), str(m.get("id", ""))))

            # Strict Group isolation: ONLY return groups where client_id is currently a member!
            groups_out: list[dict[str, Any]] = []
            removed_groups_out: list[str] = []
            if client_id:
                for g in room.get("groups", {}).values():
                    if client_id in g["members"]:
                        for m in g.get("messages", []):
                            if m.get("sender_id") and m.get("sender_id") not in (client_id, "SYSTEM"):
                                dlist = m.setdefault("delivered_to", [])
                                dmap = m.setdefault("delivered_at", {})
                                if client_id not in dlist:
                                    dlist.append(client_id)
                                    dmap[client_id] = {"ts": now_hms, "at": now, "name": viewer_name}
                                    newly_delivered.append(m)
                                elif client_id not in dmap:
                                    dmap[client_id] = {"ts": now_hms, "at": now, "name": viewer_name}
                                    newly_delivered.append(m)
                        groups_out.append(self._serialize_group_for_member_locked(g, room, client_id))
                    elif client_id in g.get("removed_ids", []):
                        removed_groups_out.append(g["id"])
                groups_out.sort(key=lambda x: x.get("created_ts", ""), reverse=True)

            if newly_delivered and self._pg_enabled():
                assert self._pg is not None
                if hasattr(self._pg, "upsert_messages_batch"):
                    self._pg.upsert_messages_batch(room["code"], newly_delivered)
                else:
                    for m in newly_delivered:
                        self._pg.upsert_message(room["code"], m)

            # Filter history so private DM / non-member group files aren't leaked in history
            visible_gids = {g["id"] for g in groups_out}
            hist_out = []
            for h in room.get("history", []):
                ctype = h.get("conv_type", "room")
                if ctype == "dm":
                    if client_id and client_id in (h.get("sender_id"), h.get("recipient_id")):
                        hist_out.append(h)
                elif ctype == "group":
                    if h.get("group_id") in visible_gids:
                        hist_out.append(h)
                else:
                    hist_out.append(h)

            return {
                "room": room["code"],
                "room_display_name": room.get("display_name", ""),
                "server_time": now,
                "room_locked": bool(room.get("locked", False)),
                "room_frozen": bool(room.get("frozen", False)),
                "room_description": room.get("description", ""),
                "peers": peers_out,
                "messages": list(room["messages"]),  # legacy / official Super Admin notices
                "dm_messages": dm_messages,
                "groups": groups_out,
                "history": hist_out,
                "deleted_ids": list(room.get("deleted_ids", [])),
                "deleted_groups": list(room.get("deleted_groups", [])),
                "removed_groups": removed_groups_out,
                "statuses": self._list_statuses_for_viewer_locked(room["code"], client_id),
            }

    # --- WhatsApp-Style Group Management ---

    def _append_group_system_msg_locked(self, g: dict[str, Any], text: str) -> None:
        g["messages"].append({
            "id": uuid.uuid4().hex[:12],
            "kind": "system",
            "conv_type": "group",
            "conv_id": g["id"],
            "group_id": g["id"],
            "sender_id": "SYSTEM",
            "sender_name": "System",
            "text": text,
            "mode": "cloud",
            "ts": time.strftime("%H:%M:%S"),
            "created_at": time.time(),
            "ok": True,
        })

    def create_group(
        self,
        room_code: str,
        creator_id: str,
        creator_name: str,
        name: str,
        member_ids: list[str] | None = None,
        member_keys: dict[str, Any] | None = None,
        description: str = "",
        only_admins_send: bool = False,
        client_ip: str = "",
        admin_mgr=None,
        is_admin: bool = False,
    ) -> dict[str, Any]:
        clean_name = (name or "").strip()[:50]
        if not clean_name:
            raise ValueError("Group name cannot be empty.")
        if not creator_id:
            raise ValueError("Creator client_id is required.")
        with self._lock:
            if not is_admin and admin_mgr is not None:
                pol = admin_mgr.get_policies()
                if pol.get("maintenance_mode"):
                    raise PolicyError(pol.get("maintenance_message") or "Maintenance mode is active.", 503)
                ban = admin_mgr.check_banned(creator_id, client_ip)
                if ban:
                    raise PolicyError(f"You are banned: {ban.get('reason', 'Access denied')}", 403)

            self._sync_room_from_pg_locked(room_code, force=True)
            room = self._get_or_create_room_locked(room_code)
            now_ts = time.time()
            # Prevent accidental duplicate groups on double-click or slow network retry (30s window)
            for existing_g in room.get("groups", {}).values():
                if (
                    existing_g.get("created_by") == creator_id
                    and str(existing_g.get("name") or "").strip().lower() == clean_name.lower()
                    and (now_ts - float(existing_g.get("updated_at", 0.0))) <= 30.0
                ):
                    return self._serialize_group_for_member_locked(existing_g, room, creator_id)

            gid = "grp_" + uuid.uuid4().hex[:10]
            now_str = time.strftime("%Y-%m-%d %H:%M:%S")
            members: dict[str, dict[str, Any]] = {}
            creator_disp = (
                room["peers"].get(creator_id, {}).get("hostname")
                or (creator_name or "").strip()[:40]
                or creator_id
            )
            members[creator_id] = {
                "client_id": creator_id,
                "name": creator_disp,
                "role": "admin",
                "joined_at": now_str,
            }
            for mid in member_ids or []:
                m = str(mid or "").strip()
                if not m or m in members:
                    continue
                m_disp = room["peers"].get(m, {}).get("hostname") or m
                members[m] = {
                    "client_id": m,
                    "name": m_disp,
                    "role": "member",
                    "joined_at": now_str,
                }

            keys_map: dict[str, Any] = {}
            if isinstance(member_keys, dict):
                for k, v in member_keys.items():
                    if k in members and isinstance(v, dict):
                        keys_map[k] = {**v, "key_version": 1}

            grp = {
                "id": gid,
                "room": room["code"],
                "name": clean_name,
                "description": (description or "").strip()[:200],
                "created_by": creator_id,
                "created_ts": now_str,
                "updated_at": time.time(),
                "members": members,
                "settings": {
                    "only_admins_send": bool(only_admins_send),
                },
                "key_version": 1,
                "member_keys": keys_map,
                "removed_ids": [],
                "messages": deque(maxlen=200),
            }
            self._append_group_system_msg_locked(grp, f'{creator_disp} created group "{clean_name}"')
            room["groups"][gid] = grp
            self._save_state_locked()
            if self._pg_enabled():
                assert self._pg is not None
                self._pg.upsert_room(room)
                self._pg.upsert_group(grp)
                for sm in grp["messages"]:
                    self._pg.upsert_message(room["code"], sm)
            return self._serialize_group_for_member_locked(grp, room, creator_id)

    def _require_group_admin_locked(self, room_code: str, group_id: str, actor_id: str, is_super_admin: bool = False) -> tuple[dict[str, Any], dict[str, Any]]:
        code = (room_code or "").strip().upper()
        self._sync_room_from_pg_locked(code, force=True)
        room = self._rooms.get(code)
        if not room:
            raise KeyError("Room not found.")
        g = room.get("groups", {}).get(group_id)
        if not g:
            raise KeyError("Group not found.")
        if not is_super_admin:
            m = g["members"].get(actor_id)
            if not m or m.get("role") != "admin":
                raise PolicyError("Only group admins can perform this action.", 403)
        return room, g

    def add_group_members(
        self,
        room_code: str,
        group_id: str,
        actor_id: str,
        member_ids: list[str],
        member_keys: dict[str, Any] | None = None,
        is_super_admin: bool = False,
    ) -> dict[str, Any]:
        with self._lock:
            room, g = self._require_group_admin_locked(room_code, group_id, actor_id, is_super_admin)
            actor_name = room["peers"].get(actor_id, {}).get("hostname") or g["members"].get(actor_id, {}).get("name") or "Admin"
            added_names: list[str] = []
            now_str = time.strftime("%Y-%m-%d %H:%M:%S")
            kv = int(g.get("key_version", 1))
            for raw_id in member_ids or []:
                mid = str(raw_id or "").strip()
                if not mid:
                    continue
                if mid not in g["members"]:
                    m_disp = room["peers"].get(mid, {}).get("hostname") or mid
                    g["members"][mid] = {
                        "client_id": mid,
                        "name": m_disp,
                        "role": "member",
                        "joined_at": now_str,
                    }
                    added_names.append(m_disp)
                removed_list = g.setdefault("removed_ids", [])
                if mid in removed_list:
                    removed_list.remove(mid)
                if isinstance(member_keys, dict) and isinstance(member_keys.get(mid), dict):
                    g["member_keys"][mid] = {**member_keys[mid], "key_version": kv}
            if added_names:
                self._append_group_system_msg_locked(g, f"{actor_name} added {', '.join(added_names)}")
            g["updated_at"] = time.time()
            self._save_state_locked()
            if self._pg_enabled():
                assert self._pg is not None
                self._pg.upsert_group(g)
                if g["messages"]:
                    self._pg.upsert_message(room["code"], g["messages"][-1])
            return self._serialize_group_for_member_locked(g, room, actor_id)

    def remove_group_member(
        self,
        room_code: str,
        group_id: str,
        actor_id: str,
        target_id: str,
        rotated_member_keys: dict[str, Any] | None = None,
        is_super_admin: bool = False,
    ) -> dict[str, Any]:
        with self._lock:
            room, g = self._require_group_admin_locked(room_code, group_id, actor_id, is_super_admin)
            tid = (target_id or "").strip()
            if tid not in g["members"]:
                raise KeyError("Member not found in group.")
            if tid == actor_id and not is_super_admin:
                raise ValueError("Use Leave Group to remove yourself.")
            actor_name = room["peers"].get(actor_id, {}).get("hostname") or g["members"].get(actor_id, {}).get("name") or "Admin"
            target_name = g["members"][tid].get("name") or tid
            g["members"].pop(tid, None)
            g["member_keys"].pop(tid, None)
            removed_list = g.setdefault("removed_ids", [])
            if tid not in removed_list:
                removed_list.append(tid)
            rotated = False
            if isinstance(rotated_member_keys, dict) and rotated_member_keys:
                new_kv = int(g.get("key_version", 1)) + 1
                g["key_version"] = new_kv
                new_map: dict[str, Any] = {}
                for mid, env in rotated_member_keys.items():
                    if mid in g["members"] and isinstance(env, dict):
                        new_map[mid] = {**env, "key_version": new_kv}
                g["member_keys"] = new_map
                rotated = True
            note = f"{actor_name} removed {target_name}" + (" · E2EE group key rotated" if rotated else "")
            self._append_group_system_msg_locked(g, note)
            g["updated_at"] = time.time()
            self._save_state_locked()
            if self._pg_enabled():
                assert self._pg is not None
                self._pg.upsert_group(g)
                if g["messages"]:
                    self._pg.upsert_message(room["code"], g["messages"][-1])
            return self._serialize_group_for_member_locked(g, room, actor_id)

    def set_group_member_role(
        self,
        room_code: str,
        group_id: str,
        actor_id: str,
        target_id: str,
        role: str,
        is_super_admin: bool = False,
    ) -> dict[str, Any]:
        if role not in ("admin", "member"):
            raise ValueError("Role must be 'admin' or 'member'.")
        with self._lock:
            room, g = self._require_group_admin_locked(room_code, group_id, actor_id, is_super_admin)
            tid = (target_id or "").strip()
            if tid not in g["members"]:
                raise KeyError("Member not found in group.")
            g["members"][tid]["role"] = role
            tname = g["members"][tid].get("name") or tid
            self._append_group_system_msg_locked(
                g,
                f"{tname} is now a Group Admin" if role == "admin" else f"{tname} is no longer a Group Admin",
            )
            g["updated_at"] = time.time()
            self._save_state_locked()
            if self._pg_enabled():
                assert self._pg is not None
                self._pg.upsert_group(g)
                if g["messages"]:
                    self._pg.upsert_message(room["code"], g["messages"][-1])
            return self._serialize_group_for_member_locked(g, room, actor_id)

    def update_group_settings(
        self,
        room_code: str,
        group_id: str,
        actor_id: str,
        name: str | None = None,
        description: str | None = None,
        only_admins_send: bool | None = None,
        is_super_admin: bool = False,
    ) -> dict[str, Any]:
        with self._lock:
            room, g = self._require_group_admin_locked(room_code, group_id, actor_id, is_super_admin)
            actor_name = room["peers"].get(actor_id, {}).get("hostname") or g["members"].get(actor_id, {}).get("name") or "Admin"
            if name is not None:
                clean = name.strip()[:50]
                if not clean:
                    raise ValueError("Group name cannot be empty.")
                if clean != g["name"]:
                    g["name"] = clean
                    self._append_group_system_msg_locked(g, f'{actor_name} renamed group to "{clean}"')
            if description is not None:
                g["description"] = description.strip()[:200]
            if only_admins_send is not None:
                val = bool(only_admins_send)
                if g["settings"].get("only_admins_send") != val:
                    g["settings"]["only_admins_send"] = val
                    self._append_group_system_msg_locked(
                        g,
                        f"{actor_name} changed settings: only admins can send messages"
                        if val else f"{actor_name} changed settings: all members can send messages",
                    )
            g["updated_at"] = time.time()
            self._save_state_locked()
            if self._pg_enabled():
                assert self._pg is not None
                self._pg.upsert_group(g)
                if g["messages"]:
                    self._pg.upsert_message(room["code"], g["messages"][-1])
            return self._serialize_group_for_member_locked(g, room, actor_id)

    def rotate_group_keys(
        self,
        room_code: str,
        group_id: str,
        actor_id: str,
        member_keys: dict[str, Any],
        is_super_admin: bool = False,
    ) -> dict[str, Any]:
        if not isinstance(member_keys, dict) or not member_keys:
            raise ValueError("member_keys map is required.")
        with self._lock:
            room, g = self._require_group_admin_locked(room_code, group_id, actor_id, is_super_admin)
            new_kv = int(g.get("key_version", 1)) + 1
            g["key_version"] = new_kv
            g["member_keys"] = {
                mid: {**env, "key_version": new_kv}
                for mid, env in member_keys.items()
                if mid in g["members"] and isinstance(env, dict)
            }
            self._append_group_system_msg_locked(g, f"E2EE group security key rotated (v{new_kv})")
            g["updated_at"] = time.time()
            self._save_state_locked()
            if self._pg_enabled():
                assert self._pg is not None
                self._pg.upsert_group(g)
                if g["messages"]:
                    self._pg.upsert_message(room["code"], g["messages"][-1])
            return self._serialize_group_for_member_locked(g, room, actor_id)

    def leave_group(self, room_code: str, group_id: str, actor_id: str) -> dict[str, Any]:
        with self._lock:
            code = (room_code or "").strip().upper()
            self._sync_room_from_pg_locked(code, force=True)
            room = self._rooms.get(code)
            if not room:
                raise KeyError("Room not found.")
            g = room.get("groups", {}).get(group_id)
            if not g or actor_id not in g["members"]:
                raise KeyError("Group not found or you are not a member.")
            actor_name = g["members"][actor_id].get("name") or actor_id
            g["members"].pop(actor_id, None)
            g["member_keys"].pop(actor_id, None)
            if not g["members"]:
                room["groups"].pop(group_id, None)
                self._record_deleted_group_locked(room, group_id)
                self._save_state_locked()
                if self._pg_enabled():
                    assert self._pg is not None
                    self._pg.delete_group(room["code"], group_id)
                return {"ok": True, "deleted": True, "group_id": group_id}
            # Ensure at least one admin remains
            if not any(m.get("role") == "admin" for m in g["members"].values()):
                next_admin = next(iter(g["members"].values()))
                next_admin["role"] = "admin"
                self._append_group_system_msg_locked(g, f"{actor_name} left · {next_admin['name']} is now Group Admin")
            else:
                self._append_group_system_msg_locked(g, f"{actor_name} left the group")
            g["updated_at"] = time.time()
            self._save_state_locked()
            if self._pg_enabled():
                assert self._pg is not None
                self._pg.upsert_group(g)
                if g["messages"]:
                    self._pg.upsert_message(room["code"], g["messages"][-1])
            return {"ok": True, "deleted": False, "group_id": group_id}

    def delete_group(self, room_code: str, group_id: str, actor_id: str = "", is_super_admin: bool = False) -> dict[str, Any]:
        with self._lock:
            room, g = self._require_group_admin_locked(room_code, group_id, actor_id, is_super_admin)
            name = g["name"]
            room["groups"].pop(group_id, None)
            self._record_deleted_group_locked(room, group_id)
            # Clean up files belonging to this group
            removed_files = 0
            for fid in [k for k, f in self._files.items() if f.get("group_id") == group_id]:
                if self._remove_file_locked(fid):
                    removed_files += 1
            self._save_state_locked()
            if self._pg_enabled():
                assert self._pg is not None
                self._pg.delete_group(room["code"], group_id)
            return {"ok": True, "group_id": group_id, "name": name, "room": room["code"], "removed_files": removed_files}

    # --- Messaging (Isolated 1-to-1 DMs, Groups, and Legacy/Admin Notices) ---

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
        recipient_id: str = "",
        group_id: str = "",
        e2ee: dict[str, Any] | None = None,
        client_ip: str = "",
        admin_mgr=None,
        is_admin: bool = False,
    ) -> dict[str, Any]:
        rec_id = (recipient_id or "").strip()
        grp_id = (group_id or "").strip()
        is_e2ee = isinstance(e2ee, dict) and bool(e2ee.get("ct"))

        with self._lock:
            if grp_id:
                self._sync_room_from_pg_locked(room_code, force=(room_code.strip().upper() not in self._rooms))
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
                    if (voice_b64 or kind == "voice") and not pol.get("allow_voice_notes", True):
                        raise PolicyError("Voice notes are disabled by Super Admin.", 403)
                    _, _, _, _, rate_lim = self._limits(admin_mgr)
                    if kind != "file":
                        self._check_rate_limit_locked(sender_id, rate_lim)
                if room.get("frozen"):
                    raise PolicyError(f"Room {room['code']} is frozen (read-only) by Super Admin.", 403)

            # Determine isolated conversation target
            target_deque: deque[dict[str, Any]]
            if grp_id:
                g = room.get("groups", {}).get(grp_id)
                if not g:
                    raise PolicyError("Group not found.", 404)
                if not is_admin:
                    member = g["members"].get(sender_id)
                    if not member:
                        raise PolicyError("You are not a member of this group.", 403)
                    if g.get("settings", {}).get("only_admins_send") and member.get("role") != "admin":
                        raise PolicyError("Only group admins can send messages in this group.", 403)
                conv_type = "group"
                conv_id = grp_id
                target_deque = g["messages"]
                g["updated_at"] = time.time()
            elif rec_id:
                conv_type = "dm"
                conv_id = dm_conv_id(sender_id, rec_id)
                target_deque = room.setdefault("dm_threads", {}).setdefault(conv_id, deque(maxlen=200))
            else:
                conv_type = "room"
                conv_id = f"room:{room['code']}"
                target_deque = room["messages"]

            now_ts = max(time.time(), float(room.get("_last_msg_ts", 0.0)) + 0.0001)
            room["_last_msg_ts"] = now_ts
            entry: dict[str, Any] = {
                "id": uuid.uuid4().hex[:12],
                "kind": kind,
                "conv_type": conv_type,
                "conv_id": conv_id,
                "direction": "in",
                "sender_id": sender_id,
                "peer_ip": sender_id,
                "sender_name": (sender_name or "Device").strip()[:40],
                "text": "" if is_e2ee else text,  # Never store plaintext when E2EE envelope is provided!
                "mode": "cloud",
                "ts": time.strftime("%H:%M:%S"),
                "created_at": now_ts,
                "ok": True,
                "delivered_to": [],
                "delivered_at": {},
                "seen_by": [],
                "seen_at": {},
                "played_by": [],
                "played_at": {},
                "is_admin": bool(is_admin),
            }
            if rec_id:
                entry["recipient_id"] = rec_id
            if grp_id:
                entry["group_id"] = grp_id
            if is_e2ee:
                entry["e2ee"] = e2ee
            else:
                if voice_b64:
                    entry["voice_b64"] = voice_b64
                    entry["voice_mime"] = voice_mime
                    entry["voice_sec"] = round(float(voice_sec or 0.0), 1)
                if reply_to:
                    entry["reply_to"] = reply_to
            if file_meta:
                entry.update(file_meta)

            target_deque.append(entry)
            self._total_messages_ever += 1
            self._save_state_locked()
            if self._pg_enabled():
                assert self._pg is not None
                # Single fast INSERT for the message (room row is already created on join)
                self._pg.upsert_message(room["code"], entry)
            return dict(entry)

    def mark_messages_seen(
        self,
        room_code: str,
        client_id: str,
        recipient_id: str = "",
        group_id: str = "",
        message_ids: list[str] | None = None,
    ) -> int:
        """Mark incoming messages in an OPENED DM or group conversation as seen by client_id with timestamp."""
        cid = (client_id or "").strip()
        if not room_code or not cid:
            return 0
        rec_id = (recipient_id or "").strip()
        grp_id = (group_id or "").strip()
        id_filter = set(str(x) for x in message_ids) if isinstance(message_ids, list) and message_ids else None
        updated_msgs: list[dict[str, Any]] = []
        now = time.time()
        now_hms = time.strftime("%H:%M:%S")
        with self._lock:
            self._sync_room_from_pg_locked(room_code, force=(room_code.strip().upper() not in self._rooms))
            room = self._rooms.get(room_code.strip().upper())
            if not room:
                return 0
            viewer_name = (room.get("peers", {}).get(cid) or {}).get("hostname", cid)
            deques = self._find_conv_deques_locked(room, recipient_id=rec_id, group_id=grp_id, sender_id=cid)
            for dq in deques:
                for m in dq:
                    if m.get("sender_id") in ("", cid, "SYSTEM"):
                        continue
                    if id_filter is not None and m.get("id") not in id_filter:
                        continue
                    dlist = m.setdefault("delivered_to", [])
                    dmap = m.setdefault("delivered_at", {})
                    slist = m.setdefault("seen_by", [])
                    smap = m.setdefault("seen_at", {})
                    changed = False
                    if cid not in dlist:
                        dlist.append(cid)
                        changed = True
                    if cid not in dmap:
                        dmap[cid] = {"ts": now_hms, "at": now, "name": viewer_name}
                        changed = True
                    if cid not in slist:
                        slist.append(cid)
                        changed = True
                    if cid not in smap:
                        smap[cid] = {"ts": now_hms, "at": now, "name": viewer_name}
                        changed = True
                    if changed:
                        updated_msgs.append(m)
            if updated_msgs:
                self._save_state_locked()
                if self._pg_enabled():
                    assert self._pg is not None
                    if hasattr(self._pg, "upsert_messages_batch"):
                        self._pg.upsert_messages_batch(room["code"], updated_msgs)
                    else:
                        for m in updated_msgs:
                            self._pg.upsert_message(room["code"], m)
            return len(updated_msgs)

    def mark_messages_played(
        self,
        room_code: str,
        client_id: str,
        recipient_id: str = "",
        group_id: str = "",
        message_ids: list[str] | None = None,
    ) -> int:
        """Mark incoming voice message(s) as played by client_id with exact timestamp (like WhatsApp)."""
        cid = (client_id or "").strip()
        if not room_code or not cid:
            return 0
        rec_id = (recipient_id or "").strip()
        grp_id = (group_id or "").strip()
        id_filter = set(str(x) for x in message_ids) if isinstance(message_ids, list) and message_ids else None
        updated_msgs: list[dict[str, Any]] = []
        now = time.time()
        now_hms = time.strftime("%H:%M:%S")
        with self._lock:
            self._sync_room_from_pg_locked(room_code, force=(room_code.strip().upper() not in self._rooms))
            room = self._rooms.get(room_code.strip().upper())
            if not room:
                return 0
            viewer_name = (room.get("peers", {}).get(cid) or {}).get("hostname", cid)
            deques = self._find_conv_deques_locked(room, recipient_id=rec_id, group_id=grp_id, sender_id=cid)
            for dq in deques:
                for m in dq:
                    if m.get("sender_id") in ("", cid, "SYSTEM"):
                        continue
                    if id_filter is not None and m.get("id") not in id_filter:
                        continue
                    dlist = m.setdefault("delivered_to", [])
                    dmap = m.setdefault("delivered_at", {})
                    slist = m.setdefault("seen_by", [])
                    smap = m.setdefault("seen_at", {})
                    plist = m.setdefault("played_by", [])
                    pmap = m.setdefault("played_at", {})
                    changed = False
                    if cid not in dlist:
                        dlist.append(cid)
                        changed = True
                    if cid not in dmap:
                        dmap[cid] = {"ts": now_hms, "at": now, "name": viewer_name}
                        changed = True
                    if cid not in slist:
                        slist.append(cid)
                        changed = True
                    if cid not in smap:
                        smap[cid] = {"ts": now_hms, "at": now, "name": viewer_name}
                        changed = True
                    if cid not in plist:
                        plist.append(cid)
                        changed = True
                    if cid not in pmap:
                        pmap[cid] = {"ts": now_hms, "at": now, "name": viewer_name}
                        changed = True
                    if changed:
                        updated_msgs.append(m)
            if updated_msgs:
                self._save_state_locked()
                if self._pg_enabled():
                    assert self._pg is not None
                    if hasattr(self._pg, "upsert_messages_batch"):
                        self._pg.upsert_messages_batch(room["code"], updated_msgs)
                    else:
                        for m in updated_msgs:
                            self._pg.upsert_message(room["code"], m)
            return len(updated_msgs)

    def fast_sync(self, room_code: str, client_id: str, since_ts: float = 0.0) -> dict[str, Any]:
        """Ultra-lightweight 250ms delta sync: returns RTC signals + newly arrived messages & receipt updates."""
        code = (room_code or "").strip().upper()[:12]
        cid = (client_id or "").strip()
        now = time.time()
        if not code or not cid:
            return {"ok": True, "server_time": now, "signals": [], "dm_messages": [], "group_messages": []}
        # Include a small 10-second overlap window so receipt updates (delivered/seen/played) arrive immediately too
        query_after = max(0.0, float(since_ts or 0.0) - 10.0) if since_ts > 0 else 0.0
        if self._pg_enabled() and hasattr(self._pg, "fast_sync_fetch"):
            assert self._pg is not None
            signals, raw_msgs_pg = self._pg.fast_sync_fetch(code, cid, after_ts=query_after, limit=35)
        else:
            signals = self.pop_rtc_signals(code, cid)
            raw_msgs_pg = None
        dm_out: list[dict[str, Any]] = []
        grp_out: list[dict[str, Any]] = []
        newly_delivered: list[dict[str, Any]] = []
        now_hms = time.strftime("%H:%M:%S")
        with self._lock:
            room = self._rooms.get(code)
            if room is None and self._pg_enabled():
                self._sync_room_from_pg_locked(code, force=True)
                room = self._rooms.get(code)
            viewer_name = ((room or {}).get("peers", {}).get(cid) or {}).get("hostname", cid)
            member_gids = {
                gid for gid, g in ((room or {}).get("groups", {}) or {}).items()
                if cid in (g.get("members") or {})
            }
            if raw_msgs_pg is not None:
                raw_msgs = raw_msgs_pg
            elif self._pg_enabled() and hasattr(self._pg, "load_recent_messages_fast"):
                assert self._pg is not None
                raw_msgs = self._pg.load_recent_messages_fast(code, after_ts=query_after, limit=35)
            else:
                raw_msgs = []
                if room:
                    for conv_id, dq in room.get("dm_threads", {}).items():
                        parts = conv_id.split(":", 2)
                        if len(parts) == 3 and cid in (parts[1], parts[2]):
                            for m in dq:
                                if float(m.get("created_at", 0.0)) > query_after:
                                    raw_msgs.append(m)
                    for gid in member_gids:
                        g = room.get("groups", {}).get(gid)
                        if g:
                            for m in g.get("messages", []):
                                if float(m.get("created_at", 0.0)) > query_after:
                                    raw_msgs.append(m)
            for m in raw_msgs:
                ctype = m.get("conv_type") or ""
                if ctype == "dm":
                    parts = str(m.get("conv_id") or "").split(":", 2)
                    if not (len(parts) == 3 and cid in (parts[1], parts[2])):
                        continue
                    if m.get("sender_id") and m.get("sender_id") != cid:
                        dlist = m.setdefault("delivered_to", [])
                        dmap = m.setdefault("delivered_at", {})
                        if cid not in dlist or cid not in dmap:
                            if cid not in dlist:
                                dlist.append(cid)
                            dmap.setdefault(cid, {"ts": now_hms, "at": now, "name": viewer_name})
                            newly_delivered.append(m)
                    dm_out.append(m)
                elif ctype == "group":
                    gid = str(m.get("group_id") or m.get("conv_id") or "")
                    if gid not in member_gids:
                        continue
                    if m.get("sender_id") and m.get("sender_id") not in (cid, "SYSTEM"):
                        dlist = m.setdefault("delivered_to", [])
                        dmap = m.setdefault("delivered_at", {})
                        if cid not in dlist or cid not in dmap:
                            if cid not in dlist:
                                dlist.append(cid)
                            dmap.setdefault(cid, {"ts": now_hms, "at": now, "name": viewer_name})
                            newly_delivered.append(m)
                    grp_out.append(m)
            if newly_delivered and self._pg_enabled():
                assert self._pg is not None
                if hasattr(self._pg, "upsert_messages_batch"):
                    self._pg.upsert_messages_batch(code, newly_delivered)
                else:
                    for m in newly_delivered:
                        self._pg.upsert_message(code, m)
        dm_out.sort(key=lambda m: (float(m.get("created_at", 0.0)), str(m.get("id", ""))))
        grp_out.sort(key=lambda m: (float(m.get("created_at", 0.0)), str(m.get("id", ""))))
        return {
            "ok": True,
            "server_time": now,
            "signals": signals,
            "dm_messages": dm_out,
            "group_messages": grp_out,
        }

    def _find_conv_deques_locked(
        self,
        room: dict[str, Any],
        recipient_id: str = "",
        group_id: str = "",
        sender_id: str = "",
    ) -> list[deque[dict[str, Any]]]:
        if group_id:
            g = room.get("groups", {}).get(group_id)
            return [g["messages"]] if g else []
        if recipient_id and sender_id:
            cid = dm_conv_id(sender_id, recipient_id)
            d = room.get("dm_threads", {}).get(cid)
            return [d] if d is not None else []
        # Search all containers (room messages, DM threads, groups)
        deques = [room["messages"]]
        deques.extend(room.get("dm_threads", {}).values())
        for g in room.get("groups", {}).values():
            deques.append(g["messages"])
        return deques

    def edit_message(
        self,
        room_code: str,
        msg_id: str,
        new_text: str = "",
        e2ee: dict[str, Any] | None = None,
        sender_id: str = "",
        recipient_id: str = "",
        group_id: str = "",
    ) -> bool:
        is_e2ee = isinstance(e2ee, dict) and bool(e2ee.get("ct"))
        clean = (new_text or "").strip()
        if (not clean and not is_e2ee) or not msg_id:
            return False
        with self._lock:
            self._sync_room_from_pg_locked(room_code, force=(room_code.upper() not in self._rooms))
            room = self._rooms.get(room_code.upper())
            if not room:
                return False
            for dq in self._find_conv_deques_locked(room, recipient_id, group_id, sender_id):
                for m in dq:
                    if m.get("id") == msg_id:
                        if m.get("kind") == "admin_notice" or m.get("sender_id") == "SUPER_ADMIN":
                            raise PolicyError("Official notices cannot be edited.", 403)
                        is_private = m.get("conv_type") in ("dm", "group")
                        if is_private and (not sender_id or (m.get("sender_id") and m.get("sender_id") != sender_id)):
                            raise PolicyError("You can only edit your own messages.", 403)
                        if sender_id and m.get("sender_id") and m.get("sender_id") != sender_id:
                            raise PolicyError("You can only edit your own messages.", 403)
                        if is_e2ee:
                            m["e2ee"] = e2ee
                            m["text"] = ""
                        else:
                            m["text"] = clean
                        m["edited"] = True
                        self._save_state_locked()
                        if self._pg_enabled():
                            assert self._pg is not None
                            self._pg.upsert_message(room["code"], m)
                        return True
            return False

    def delete_message(
        self,
        room_code: str,
        msg_id: str,
        sender_id: str = "",
        recipient_id: str = "",
        group_id: str = "",
        is_admin: bool = False,
    ) -> bool:
        if not msg_id:
            return False
        with self._lock:
            self._sync_room_from_pg_locked(room_code, force=(room_code.upper() not in self._rooms))
            room = self._rooms.get(room_code.upper())
            if not room:
                return False
            # Check legacy room messages (protect official admin notices from non-admin deletion)
            target_rm = next((m for m in room["messages"] if m.get("id") == msg_id), None)
            if target_rm is not None:
                if (target_rm.get("is_admin") or target_rm.get("kind") == "admin_notice") and not is_admin:
                    return False
                room["messages"] = deque((m for m in room["messages"] if m.get("id") != msg_id), maxlen=200)
                self._record_deleted_id_locked(room, msg_id)
                self._save_state_locked()
                if self._pg_enabled():
                    assert self._pg is not None
                    self._pg.delete_message(room["code"], msg_id)
                return True
            # Check DM threads (require admin or participant + author)
            for cid, dq in list(room.get("dm_threads", {}).items()):
                parts = cid.split(":", 2)
                if not is_admin and (not sender_id or (len(parts) == 3 and sender_id not in (parts[1], parts[2]))):
                    continue
                hit = next((m for m in dq if m.get("id") == msg_id), None)
                if hit is not None:
                    if not is_admin and hit.get("sender_id") and hit.get("sender_id") != sender_id:
                        continue
                    kept = deque((m for m in dq if m.get("id") != msg_id), maxlen=200)
                    room["dm_threads"][cid] = kept
                    self._record_deleted_id_locked(room, msg_id)
                    self._save_state_locked()
                    if self._pg_enabled():
                        assert self._pg is not None
                        self._pg.delete_message(room["code"], msg_id)
                    return True
            # Check groups (require super admin, group admin, or original author)
            for gid, g in room.get("groups", {}).items():
                if group_id and gid != group_id:
                    continue
                if not is_admin and (not sender_id or sender_id not in g["members"]):
                    continue
                dq = g["messages"]
                hit = next((m for m in dq if m.get("id") == msg_id), None)
                if hit is not None:
                    is_grp_admin = g["members"].get(sender_id, {}).get("role") == "admin"
                    if not is_admin and not is_grp_admin and hit.get("sender_id") and hit.get("sender_id") != sender_id:
                        continue
                    kept = deque((m for m in dq if m.get("id") != msg_id), maxlen=200)
                    g["messages"] = kept
                    self._record_deleted_id_locked(room, msg_id)
                    self._save_state_locked()
                    if self._pg_enabled():
                        assert self._pg is not None
                        self._pg.delete_message(room["code"], msg_id)
                    return True
            return False

    def clear_messages(
        self,
        room_code: str,
        sender_id: str = "",
        recipient_id: str = "",
        group_id: str = "",
        is_admin: bool = False,
    ) -> None:
        with self._lock:
            self._sync_room_from_pg_locked(room_code, force=(room_code.upper() not in self._rooms))
            room = self._rooms.get(room_code.upper())
            if not room:
                return
            if group_id:
                g = room.get("groups", {}).get(group_id)
                if g and (is_admin or (sender_id in g["members"] and g["members"][sender_id].get("role") == "admin")):
                    for m in g["messages"]:
                        self._record_deleted_id_locked(room, str(m.get("id") or ""))
                    g["messages"].clear()
                    self._save_state_locked()
                    if self._pg_enabled():
                        assert self._pg is not None
                        self._pg.clear_conv_messages(room["code"], group_id)
                return
            if recipient_id and sender_id:
                cid = dm_conv_id(sender_id, recipient_id)
                if cid in room.get("dm_threads", {}):
                    for m in room["dm_threads"][cid]:
                        self._record_deleted_id_locked(room, str(m.get("id") or ""))
                    room["dm_threads"][cid].clear()
                    self._save_state_locked()
                    if self._pg_enabled():
                        assert self._pg is not None
                        self._pg.clear_conv_messages(room["code"], cid)
                return
            if not is_admin:
                return
            for m in room["messages"]:
                self._record_deleted_id_locked(room, str(m.get("id") or ""))
            room["messages"].clear()
            self._save_state_locked()
            if self._pg_enabled():
                assert self._pg is not None
                self._pg.clear_conv_messages(room["code"], f"room:{room['code']}")

    # --- High-Speed In-Memory Chunked File Relay (Supports E2EE Ciphertext Blobs) ---

    def _record_file_history_locked(
        self,
        room: dict[str, Any],
        filename: str,
        sender_name: str,
        size_bytes: int,
        conv_type: str = "room",
        sender_id: str = "",
        recipient_id: str = "",
        group_id: str = "",
        e2ee_file: bool = False,
    ) -> None:
        room.setdefault("history", deque(maxlen=100)).appendleft({
            "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
            "direction": "Relayed (E2EE)" if e2ee_file else "Relayed",
            "mode": "cloud",
            "conv_type": conv_type,
            "sender_id": sender_id,
            "recipient_id": recipient_id,
            "group_id": group_id,
            "peer": sender_name or "Device",
            "item": filename,
            "files": 1,
            "bytes": int(size_bytes),
            "mb": round(size_bytes / (1024 * 1024), 2),
            "mbps": 0.0,
            "status": "OK",
            "ok": True,
        })

    def _validate_upload_access_locked(
        self,
        room: dict[str, Any],
        sender_id: str,
        group_id: str,
        is_admin: bool,
    ) -> None:
        if is_admin:
            return
        if room.get("frozen"):
            raise PolicyError(f"Room {room['code']} is frozen (read-only) by Super Admin.", 403)
        if group_id:
            g = room.get("groups", {}).get(group_id)
            if not g:
                raise PolicyError("Group not found.", 404)
            member = g["members"].get(sender_id)
            if not member:
                raise PolicyError("You are not a member of this group.", 403)
            if g.get("settings", {}).get("only_admins_send") and member.get("role") != "admin":
                raise PolicyError("Only group admins can share files in this group.", 403)

    def init_file(
        self,
        room_code: str,
        filename: str,
        size_bytes: int,
        total_chunks: int,
        sender_id: str,
        sender_name: str,
        mime: str = "application/octet-stream",
        recipient_id: str = "",
        group_id: str = "",
        e2ee_file: bool = False,
        e2ee: dict[str, Any] | None = None,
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
            self._sync_room_from_pg_locked(room_code, force=(room_code.strip().upper() not in self._rooms))
            room = self._get_or_create_room_locked(room_code)
            self._validate_upload_access_locked(room, sender_id, (group_id or "").strip(), is_admin)
            fid = uuid.uuid4().hex[:16]
            now = time.time()
            self._files[fid] = {
                "id": fid,
                "room": room["code"],
                "recipient_id": (recipient_id or "").strip(),
                "group_id": (group_id or "").strip(),
                "e2ee_file": bool(e2ee_file),
                "e2ee": e2ee if isinstance(e2ee, dict) else None,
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
            self._persist_file_meta_locked(self._files[fid])
            return {"file_id": fid, "total_chunks": total_chunks}

    def _file_meta_for_pg(self, f: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in f.items() if k != "chunks"}

    def _persist_file_meta_locked(self, f: dict[str, Any]) -> None:
        if self._pg_enabled() and hasattr(self._pg, "upsert_file_meta"):
            assert self._pg is not None
            self._pg.upsert_file_meta(f["id"], f.get("room", ""), self._file_meta_for_pg(f), bool(f.get("complete")))

    def _load_file_from_pg_locked(self, file_id: str, include_chunks: bool = True) -> dict[str, Any] | None:
        if not self._pg_enabled() or not hasattr(self._pg, "load_file_meta"):
            return None
        assert self._pg is not None
        meta = self._pg.load_file_meta(file_id)
        if not meta:
            return None
        chunks = self._pg.load_file_chunks(file_id) if (include_chunks and hasattr(self._pg, "load_file_chunks")) else {}
        stored = sum(len(b) for b in chunks.values()) if include_chunks else int(meta.get("stored_bytes") or 0)
        entry = dict(meta)
        entry["chunks"] = chunks
        prev_stored = int(self._files.get(file_id, {}).get("stored_bytes", 0))
        if include_chunks:
            entry["stored_bytes"] = stored
            self._total_file_bytes = max(0, self._total_file_bytes - prev_stored) + stored
        else:
            entry["stored_bytes"] = 0
            if prev_stored:
                self._total_file_bytes = max(0, self._total_file_bytes - prev_stored)
        self._files[file_id] = entry
        return entry

    def put_chunk(self, file_id: str, chunk_idx: int, data: bytes, admin_mgr=None) -> dict[str, Any]:
        max_file, max_mem, _, _, _ = self._limits(admin_mgr)
        if len(data) > max_file:
            raise ValueError(f"Chunk exceeds {max_file // (1024 * 1024)} MB limit.")
        with self._lock:
            f = self._files.get(file_id)
            if not f:
                f = self._load_file_from_pg_locked(file_id, include_chunks=False)
            if not f:
                raise KeyError("Upload session expired or not found.")
            if chunk_idx < 0 or chunk_idx >= f["total_chunks"]:
                raise ValueError("Chunk index out of range.")
            old = f["chunks"].get(chunk_idx)
            old_len = len(old) if old is not None else 0
            delta = len(data) - old_len
            if f["stored_bytes"] + delta > max_file:
                raise ValueError(f"File exceeds {max_file // (1024 * 1024)} MB limit.")
            if self._total_file_bytes + delta > max_mem:
                self._prune_locked(admin_mgr)
            f["chunks"][chunk_idx] = data
            f["stored_bytes"] += delta
            self._total_file_bytes += delta
            f["updated_at"] = time.time()
            if self._pg_enabled() and hasattr(self._pg, "put_file_chunk"):
                assert self._pg is not None
                self._pg.put_file_chunk(file_id, chunk_idx, data)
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

    def finalize_file(
        self,
        file_id: str,
        reply_to: dict[str, Any] | None = None,
        e2ee: dict[str, Any] | None = None,
        caption: str = "",
        admin_mgr=None,
        is_admin: bool = False,
    ) -> dict[str, Any]:
        with self._lock:
            f = self._files.get(file_id)
            if not f or len(f.get("chunks", {})) < int(f.get("total_chunks", 1)):
                # Load any chunks uploaded across other serverless instances from Neon Postgres
                pg_f = self._load_file_from_pg_locked(file_id, include_chunks=True)
                if pg_f:
                    if f:
                        for idx, cbytes in (f.get("chunks") or {}).items():
                            pg_f["chunks"].setdefault(idx, cbytes)
                        pg_f["stored_bytes"] = sum(len(b) for b in pg_f["chunks"].values())
                    f = pg_f
            if not f:
                raise KeyError("File not found.")
            if len(f["chunks"]) != f["total_chunks"]:
                raise ValueError("Not all chunks uploaded yet.")
            f["complete"] = True
            f["updated_at"] = time.time()
            self._persist_file_meta_locked(f)
            self._total_files_ever += 1
            self._total_bytes_relayed += f["stored_bytes"]
            room = self._get_or_create_room_locked(f["room"])
            rec_id = f.get("recipient_id", "")
            grp_id = f.get("group_id", "")
            ctype = "group" if grp_id else ("dm" if rec_id else "room")
            use_e2ee = e2ee if isinstance(e2ee, dict) else f.get("e2ee")
            self._record_file_history_locked(
                room, f["filename"], f["sender_name"], f["stored_bytes"],
                conv_type=ctype, sender_id=f["sender_id"], recipient_id=rec_id,
                group_id=grp_id, e2ee_file=bool(f.get("e2ee_file")),
            )
            clean_caption = (caption or "").strip()[:500]
            stored_mime = f.get("mime") or "application/octet-stream"
            if not f.get("e2ee_file") and stored_mime == "application/octet-stream":
                stored_mime = mimetypes.guess_type(f["filename"])[0] or stored_mime
            msg = self.add_message(
                room_code=f["room"],
                sender_id=f["sender_id"],
                sender_name=f["sender_name"],
                text=clean_caption or f"Sent {f['filename']}",
                reply_to=reply_to,
                kind="file",
                recipient_id=rec_id,
                group_id=grp_id,
                e2ee=use_e2ee,
                file_meta={
                    "file_id": file_id,
                    "file_name": "Encrypted File" if f.get("e2ee_file") else f["filename"],
                    "file_bytes": f["stored_bytes"],
                    "total_bytes": f["stored_bytes"],
                    "file_mime": stored_mime,
                    "caption": "" if f.get("e2ee_file") else clean_caption,
                    "e2ee_file": bool(f.get("e2ee_file")),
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
        caption: str = "",
        recipient_id: str = "",
        group_id: str = "",
        e2ee_file: bool = False,
        e2ee: dict[str, Any] | None = None,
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
        rec_id = (recipient_id or "").strip()
        grp_id = (group_id or "").strip()
        with self._lock:
            self._prune_locked(admin_mgr)
            self._sync_room_from_pg_locked(room_code, force=(room_code.strip().upper() not in self._rooms))
            room = self._get_or_create_room_locked(room_code)
            self._validate_upload_access_locked(room, sender_id, grp_id, is_admin)
            fid = uuid.uuid4().hex[:16]
            now = time.time()
            clean_name = os.path.basename(filename or "file.bin") or "file.bin"
            clean_caption = (caption or "").strip()[:500]
            resolved_mime = mime or "application/octet-stream"
            if not e2ee_file and resolved_mime == "application/octet-stream":
                resolved_mime = mimetypes.guess_type(clean_name)[0] or resolved_mime
            self._files[fid] = {
                "id": fid,
                "room": room["code"],
                "recipient_id": rec_id,
                "group_id": grp_id,
                "e2ee_file": bool(e2ee_file),
                "filename": clean_name,
                "size_bytes": len(data),
                "total_chunks": 1,
                "mime": resolved_mime,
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
            # Persist encrypted binary + meta to Neon Postgres so ANY serverless instance can serve downloads!
            self._persist_file_meta_locked(self._files[fid])
            if self._pg_enabled() and hasattr(self._pg, "put_file_chunk"):
                assert self._pg is not None
                self._pg.put_file_chunk(fid, 0, data)
            self._total_file_bytes += len(data)
            self._total_files_ever += 1
            self._total_bytes_relayed += len(data)
            ctype = "group" if grp_id else ("dm" if rec_id else "room")
            self._record_file_history_locked(
                room, clean_name, sender_name, len(data),
                conv_type=ctype, sender_id=sender_id, recipient_id=rec_id,
                group_id=grp_id, e2ee_file=bool(e2ee_file),
            )
            meta: dict[str, Any] = {
                "file_id": fid,
                "file_name": "Encrypted File" if e2ee_file else clean_name,
                "file_bytes": len(data),
                "total_bytes": len(data),
                "file_mime": resolved_mime,
                "caption": "" if e2ee_file else clean_caption,
                "e2ee_file": bool(e2ee_file),
                "download_url": f"/api/cloud/download/{fid}",
            }
            if not e2ee_file and len(data) <= 512 * 1024:
                meta["file_b64"] = base64.b64encode(data).decode("ascii")
            msg = self.add_message(
                room_code=room["code"],
                sender_id=sender_id,
                sender_name=sender_name,
                text=clean_caption or f"Sent {clean_name}",
                reply_to=reply_to,
                kind="file",
                recipient_id=rec_id,
                group_id=grp_id,
                e2ee=e2ee,
                file_meta=meta,
                is_admin=True,
            )
            msg["is_admin"] = bool(is_admin)
            return {"ok": True, "file_id": fid, "message": msg}

    def store_status_media_direct(
        self,
        room_code: str,
        filename: str,
        data: bytes,
        sender_id: str,
        mime: str = "video/mp4",
        client_ip: str = "",
        admin_mgr=None,
        is_admin: bool = False,
    ) -> dict[str, Any]:
        """Store a status video/photo binary (persisted to Neon Postgres) without posting a chat message."""
        max_status_bytes = 32 * 1024 * 1024
        if not is_admin and admin_mgr is not None:
            pol = admin_mgr.get_policies()
            if pol.get("maintenance_mode"):
                raise PolicyError(pol.get("maintenance_message") or "Maintenance mode is active.", 503)
            ban = admin_mgr.check_banned(sender_id, client_ip)
            if ban:
                raise PolicyError(f"You are banned: {ban.get('reason', 'Access denied')}", 403)
            mute = admin_mgr.is_muted(sender_id)
            if mute:
                raise PolicyError(f"You are muted: {mute.get('reason', 'Muted by Super Admin')}", 403)
        if not data or len(data) > max_status_bytes:
            raise ValueError("Status media must be between 1 byte and 32 MB.")
        code = (room_code or "").strip().upper()[:12]
        if not code:
            raise ValueError("Room code is required.")
        clean_name = os.path.basename(filename or "status.mp4") or "status.mp4"
        resolved_mime = (mime or "").strip() or mimetypes.guess_type(clean_name)[0] or "video/mp4"
        fid = "sm_" + uuid.uuid4().hex[:14]
        now = time.time()
        with self._lock:
            self._prune_locked(admin_mgr)
            self._files[fid] = {
                "id": fid,
                "room": code,
                "is_status_media": True,
                "e2ee_file": False,
                "filename": clean_name,
                "size_bytes": len(data),
                "total_chunks": 1,
                "mime": resolved_mime,
                "sender_id": sender_id,
                "sender_name": sender_id,
                "client_ip": client_ip,
                "chunks": {0: data},
                "stored_bytes": len(data),
                "complete": True,
                "created_at": now,
                "created_ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                "updated_at": now,
            }
            self._persist_file_meta_locked(self._files[fid])
            if self._pg_enabled() and hasattr(self._pg, "put_file_chunk"):
                assert self._pg is not None
                self._pg.put_file_chunk(fid, 0, data)
            self._total_file_bytes += len(data)
            return {
                "ok": True,
                "file_id": fid,
                "media_url": f"/api/cloud/status-media/{fid}",
                "mime": resolved_mime,
                "size_bytes": len(data),
            }

    def init_status_media(
        self,
        room_code: str,
        filename: str,
        size_bytes: int,
        total_chunks: int,
        sender_id: str,
        mime: str = "video/mp4",
        client_ip: str = "",
        admin_mgr=None,
        is_admin: bool = False,
    ) -> dict[str, Any]:
        """Initialize chunked status video upload (for videos > 3.2 MB up to 32 MB)."""
        max_status_bytes = 32 * 1024 * 1024
        if not is_admin and admin_mgr is not None:
            pol = admin_mgr.get_policies()
            if pol.get("maintenance_mode"):
                raise PolicyError(pol.get("maintenance_message") or "Maintenance mode is active.", 503)
            ban = admin_mgr.check_banned(sender_id, client_ip)
            if ban:
                raise PolicyError(f"You are banned: {ban.get('reason', 'Access denied')}", 403)
            mute = admin_mgr.is_muted(sender_id)
            if mute:
                raise PolicyError(f"You are muted: {mute.get('reason', 'Muted by Super Admin')}", 403)
        if size_bytes <= 0 or size_bytes > max_status_bytes:
            raise ValueError("Status video exceeds 32 MB limit.")
        if total_chunks < 1 or total_chunks > 100:
            raise ValueError("Invalid chunk count.")
        code = (room_code or "").strip().upper()[:12]
        if not code:
            raise ValueError("Room code is required.")
        clean_name = os.path.basename(filename or "status.mp4") or "status.mp4"
        resolved_mime = (mime or "").strip() or mimetypes.guess_type(clean_name)[0] or "video/mp4"
        fid = "sm_" + uuid.uuid4().hex[:14]
        now = time.time()
        with self._lock:
            self._prune_locked(admin_mgr)
            self._files[fid] = {
                "id": fid,
                "room": code,
                "is_status_media": True,
                "e2ee_file": False,
                "filename": clean_name,
                "size_bytes": int(size_bytes),
                "total_chunks": int(total_chunks),
                "mime": resolved_mime,
                "sender_id": sender_id,
                "sender_name": sender_id,
                "client_ip": client_ip,
                "chunks": {},
                "stored_bytes": 0,
                "complete": False,
                "created_at": now,
                "created_ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                "updated_at": now,
            }
            self._persist_file_meta_locked(self._files[fid])
            return {"ok": True, "file_id": fid, "total_chunks": int(total_chunks), "mime": resolved_mime}

    def finalize_status_media(self, file_id: str) -> dict[str, Any]:
        """Finalize a chunked status video upload across serverless instances without creating a chat message."""
        with self._lock:
            f = self._files.get(file_id)
            if not f or len(f.get("chunks", {})) < int(f.get("total_chunks", 1)):
                pg_f = self._load_file_from_pg_locked(file_id, include_chunks=True)
                if pg_f:
                    if f:
                        for idx, cbytes in (f.get("chunks") or {}).items():
                            pg_f["chunks"].setdefault(idx, cbytes)
                        pg_f["stored_bytes"] = sum(len(b) for b in pg_f["chunks"].values())
                    f = pg_f
            if not f:
                raise KeyError("Status media upload not found.")
            if len(f["chunks"]) != int(f["total_chunks"]):
                raise ValueError("Not all status video chunks uploaded yet.")
            f["complete"] = True
            f["updated_at"] = time.time()
            self._persist_file_meta_locked(f)
            return {
                "ok": True,
                "file_id": file_id,
                "media_url": f"/api/cloud/status-media/{file_id}",
                "mime": f.get("mime") or "video/mp4",
                "size_bytes": int(f.get("stored_bytes") or 0),
            }

    def get_file(self, file_id: str) -> dict[str, Any] | None:
        with self._lock:
            f = self._files.get(file_id)
            if not f or not f.get("complete") or len(f.get("chunks", {})) < int(f.get("total_chunks", 1)):
                # Serverless cache miss: hydrate encrypted bytes from Neon Postgres
                pg_f = self._load_file_from_pg_locked(file_id, include_chunks=True)
                if pg_f and pg_f.get("complete") and len(pg_f.get("chunks", {})) >= int(pg_f.get("total_chunks", 1)):
                    f = pg_f
                else:
                    return None
            f["updated_at"] = time.time()
            return f

    def get_file_meta(self, file_id: str) -> dict[str, Any] | None:
        """Return lightweight file metadata without loading all chunks into RAM (for Vercel chunked downloads)."""
        with self._lock:
            f = self._files.get(file_id)
            if f and f.get("complete"):
                f["updated_at"] = time.time()
                return self._file_meta_for_pg(f)
            if self._pg_enabled() and hasattr(self._pg, "load_file_meta"):
                assert self._pg is not None
                meta = self._pg.load_file_meta(file_id)
                if meta and meta.get("complete"):
                    return meta
            return None

    def get_file_chunk(self, file_id: str, chunk_idx: int) -> bytes | None:
        """Return a single chunk's bytes (keeps Vercel serverless responses safely under 4.5 MB)."""
        with self._lock:
            f = self._files.get(file_id)
            if f and chunk_idx in f.get("chunks", {}):
                f["updated_at"] = time.time()
                return f["chunks"][chunk_idx]
        if self._pg_enabled() and hasattr(self._pg, "load_file_chunk"):
            assert self._pg is not None
            return self._pg.load_file_chunk(file_id, chunk_idx)
        return None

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
            if self._pg_enabled():
                assert self._pg is not None
                self._pg.push_rtc_signal(room["code"], item)
            return item

    def push_rtc_signals_batch(
        self,
        room_code: str,
        from_id: str,
        from_name: str,
        to_ids: list[str],
        sig_type: str,
        payload: Any = None,
    ) -> list[dict[str, Any]]:
        """Fan out an RTC signal (e.g., instant group meet_ring) to multiple recipients in one batch."""
        clean_targets = [str(t).strip() for t in (to_ids or []) if str(t).strip() and str(t).strip() != from_id]
        if not room_code or not clean_targets:
            return []
        now = time.time()
        clean_name = (from_name or "Device").strip()[:40]
        items: list[dict[str, Any]] = []
        with self._lock:
            room = self._get_or_create_room_locked(room_code)
            signals = room.setdefault("rtc_signals", deque(maxlen=400))
            for tid in clean_targets:
                item = {
                    "id": uuid.uuid4().hex[:10],
                    "from_id": from_id,
                    "from_name": clean_name,
                    "to_id": tid,
                    "type": sig_type,
                    "payload": payload,
                    "ts": now,
                }
                signals.append(item)
                items.append(item)
            if self._pg_enabled():
                assert self._pg is not None
                if hasattr(self._pg, "push_rtc_signals_batch"):
                    self._pg.push_rtc_signals_batch(room["code"], items)
                else:
                    for it in items:
                        self._pg.push_rtc_signal(room["code"], it)
            return items

    def pop_rtc_signals(self, room_code: str, client_id: str) -> list[dict[str, Any]]:
        if not room_code or not client_id:
            return []
        norm_code = room_code.strip().upper()[:12]
        if self._pg_enabled():
            assert self._pg is not None
            return self._pg.pop_rtc_signals(norm_code, client_id)
        with self._lock:
            room = self._rooms.get(norm_code)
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

    # --- Google Meet / Zoom-Style Open-Link Group Meetings ---

    def _norm_meet_code(self, raw: str) -> str:
        clean = "".join(ch for ch in (raw or "").strip().upper() if ch.isalnum() or ch == "-")[:16]
        return clean

    def _load_meeting_locked(self, code: str) -> dict[str, Any] | None:
        c = self._norm_meet_code(code)
        if not c:
            return None
        if self._pg_enabled():
            assert self._pg is not None
            snap = self._pg.load_meeting(c)
            if snap:
                self._meetings[c] = snap
        return self._meetings.get(c)

    def _serialize_meeting_locked(self, m: dict[str, Any]) -> dict[str, Any]:
        now = time.time()
        parts_out = []
        stale_ids = []
        for cid, p in (m.get("participants") or {}).items():
            if now - float(p.get("last_seen_ts", 0)) > 30.0:
                stale_ids.append(cid)
                continue
            parts_out.append({
                "client_id": cid,
                "display_name": p.get("display_name") or cid,
                "avatar_url": p.get("avatar_url") or "",
                "cam_on": bool(p.get("cam_on", False)),
                "mic_on": bool(p.get("mic_on", True)),
                "screen_on": bool(p.get("screen_on", False)),
                "hand_raised": bool(p.get("hand_raised", False)),
                "is_host": cid == m.get("host_id"),
                "joined_at": float(p.get("joined_at", now)),
            })
        for cid in stale_ids:
            m["participants"].pop(cid, None)
        parts_out.sort(key=lambda x: (not x["is_host"], x["joined_at"]))
        return {
            "code": m["code"],
            "title": m.get("title") or "Group Meeting",
            "host_id": m.get("host_id") or "",
            "host_name": m.get("host_name") or "Host",
            "room_code": m.get("room_code") or "",
            "group_id": m.get("group_id") or "",
            "ended": bool(m.get("ended", False)),
            "created_at": float(m.get("created_at", now)),
            "participant_count": len(parts_out),
            "participants": parts_out,
            "join_path": f"/?meet={m['code']}",
        }

    def create_meeting(
        self,
        host_id: str,
        host_name: str,
        title: str = "Group Meeting",
        room_code: str = "",
        group_id: str = "",
        avatar_url: str = "",
        admin_mgr=None,
        is_admin: bool = False,
    ) -> dict[str, Any]:
        if not is_admin and admin_mgr is not None:
            pol = admin_mgr.get_policies()
            if pol.get("maintenance_mode"):
                raise PolicyError(pol.get("maintenance_message") or "Maintenance mode is active.", 503)
            if not pol.get("allow_video_calls", True):
                raise PolicyError("Meetings & video calls are disabled by Super Admin.", 403)
        cid = (host_id or "").strip() or uuid.uuid4().hex[:12]
        cname = (host_name or "Host").strip()[:40] or "Host"
        clean_title = (title or "Group Meeting").strip()[:80] or "Group Meeting"
        code = "MEET-" + _gen_room_code(6)
        now = time.time()
        with self._lock:
            meeting = {
                "code": code,
                "title": clean_title,
                "host_id": cid,
                "host_name": cname,
                "room_code": (room_code or "").strip().upper(),
                "group_id": (group_id or "").strip(),
                "ended": False,
                "created_at": now,
                "updated_at": now,
                "participants": {
                    cid: {
                        "client_id": cid,
                        "display_name": cname,
                        "avatar_url": sanitize_avatar_url(avatar_url),
                        "cam_on": True,
                        "mic_on": True,
                        "screen_on": False,
                        "hand_raised": False,
                        "joined_at": now,
                        "last_seen_ts": now,
                    }
                },
            }
            self._meetings[code] = meeting
            if self._pg_enabled():
                assert self._pg is not None
                self._pg.upsert_meeting(meeting)
            return self._serialize_meeting_locked(meeting)

    def get_meeting_info(self, code: str) -> dict[str, Any] | None:
        with self._lock:
            m = self._load_meeting_locked(code)
            if not m:
                return None
            return self._serialize_meeting_locked(m)

    def join_meeting(
        self,
        code: str,
        client_id: str = "",
        display_name: str = "Guest",
        avatar_url: str = "",
        cam_on: bool = True,
        mic_on: bool = True,
        screen_on: bool = False,
        admin_mgr=None,
        is_admin: bool = False,
    ) -> dict[str, Any]:
        if not is_admin and admin_mgr is not None:
            pol = admin_mgr.get_policies()
            if pol.get("maintenance_mode"):
                raise PolicyError(pol.get("maintenance_message") or "Maintenance mode is active.", 503)
            if not pol.get("allow_video_calls", True):
                raise PolicyError("Meetings & video calls are disabled by Super Admin.", 403)
        c = self._norm_meet_code(code)
        cid = (client_id or "").strip() or ("guest_" + uuid.uuid4().hex[:10])
        cname = (display_name or "Guest").strip()[:40] or "Guest"
        now = time.time()
        with self._lock:
            m = self._load_meeting_locked(c)
            if not m:
                raise KeyError("Meeting not found or has ended.")
            if m.get("ended"):
                raise PolicyError("This meeting has been ended by the host.", 410)
            prev = (m.get("participants") or {}).get(cid, {})
            m.setdefault("participants", {})[cid] = {
                "client_id": cid,
                "display_name": cname,
                "avatar_url": sanitize_avatar_url(avatar_url) if avatar_url else prev.get("avatar_url", ""),
                "cam_on": bool(cam_on),
                "mic_on": bool(mic_on),
                "screen_on": bool(screen_on),
                "hand_raised": bool(prev.get("hand_raised", False)),
                "joined_at": float(prev.get("joined_at", now)),
                "last_seen_ts": now,
            }
            m["updated_at"] = now
            if self._pg_enabled():
                assert self._pg is not None
                self._pg.upsert_meeting(m)
            return {"ok": True, "client_id": cid, "meeting": self._serialize_meeting_locked(m)}

    def heartbeat_meeting(
        self,
        code: str,
        client_id: str,
        display_name: str = "",
        avatar_url: str | None = None,
        cam_on: bool | None = None,
        mic_on: bool | None = None,
        screen_on: bool | None = None,
        hand_raised: bool | None = None,
    ) -> dict[str, Any]:
        c = self._norm_meet_code(code)
        cid = (client_id or "").strip()
        now = time.time()
        with self._lock:
            m = self._load_meeting_locked(c)
            if not m:
                return {"ok": False, "ended": True, "participants": [], "signals": []}
            if m.get("ended"):
                return {"ok": False, "ended": True, "meeting": self._serialize_meeting_locked(m), "participants": [], "signals": []}
            if cid:
                p = m.setdefault("participants", {}).get(cid)
                state_changed = False
                if p is None:
                    state_changed = True
                    p = {
                        "client_id": cid,
                        "display_name": (display_name or "Guest").strip()[:40] or "Guest",
                        "avatar_url": sanitize_avatar_url(avatar_url) if avatar_url else "",
                        "cam_on": bool(cam_on) if cam_on is not None else False,
                        "mic_on": bool(mic_on) if mic_on is not None else True,
                        "screen_on": bool(screen_on) if screen_on is not None else False,
                        "hand_raised": bool(hand_raised) if hand_raised is not None else False,
                        "joined_at": now,
                        "last_seen_ts": now,
                    }
                    m["participants"][cid] = p
                else:
                    if display_name:
                        new_name = display_name.strip()[:40] or p["display_name"]
                        if new_name != p.get("display_name"):
                            p["display_name"] = new_name
                            state_changed = True
                    if avatar_url is not None:
                        new_av = sanitize_avatar_url(avatar_url)
                        if new_av != p.get("avatar_url"):
                            p["avatar_url"] = new_av
                            state_changed = True
                    if cam_on is not None and bool(cam_on) != bool(p.get("cam_on")):
                        p["cam_on"] = bool(cam_on)
                        state_changed = True
                    if mic_on is not None and bool(mic_on) != bool(p.get("mic_on")):
                        p["mic_on"] = bool(mic_on)
                        state_changed = True
                    if screen_on is not None and bool(screen_on) != bool(p.get("screen_on")):
                        p["screen_on"] = bool(screen_on)
                        state_changed = True
                    if hand_raised is not None and bool(hand_raised) != bool(p.get("hand_raised")):
                        p["hand_raised"] = bool(hand_raised)
                        state_changed = True
                    p["last_seen_ts"] = now
                m["updated_at"] = now
                # Only write meeting JSON to Postgres when state changed OR >5s since last persist
                # (keeps 200ms WebRTC handshake heartbeats fast & lock-free!)
                last_pg_ts = float(m.get("_last_pg_write_ts", 0.0))
                if self._pg_enabled() and (state_changed or (now - last_pg_ts) >= 5.0):
                    assert self._pg is not None
                    m["_last_pg_write_ts"] = now
                    self._pg.upsert_meeting(m)
            ser = self._serialize_meeting_locked(m)
        signals = self.pop_rtc_signals(c, cid) if cid else []
        return {"ok": True, "ended": False, "meeting": ser, "participants": ser["participants"], "signals": signals}

    def leave_meeting(self, code: str, client_id: str, end_for_all: bool = False) -> dict[str, Any]:
        c = self._norm_meet_code(code)
        cid = (client_id or "").strip()
        with self._lock:
            m = self._load_meeting_locked(c)
            if not m:
                return {"ok": True, "ended": True}
            if end_for_all and cid and cid == m.get("host_id"):
                m["ended"] = True
                m["participants"] = {}
                m["updated_at"] = time.time()
                if self._pg_enabled():
                    assert self._pg is not None
                    self._pg.upsert_meeting(m)
                return {"ok": True, "ended": True}
            m.get("participants", {}).pop(cid, None)
            m["updated_at"] = time.time()
            if self._pg_enabled():
                assert self._pg is not None
                self._pg.upsert_meeting(m)
            return {"ok": True, "ended": bool(m.get("ended", False))}

    def push_meeting_signal(
        self,
        code: str,
        from_id: str,
        from_name: str,
        to_id: str,
        sig_type: str,
        payload: Any = None,
    ) -> dict[str, Any]:
        c = self._norm_meet_code(code)
        return self.push_rtc_signal(
            room_code=c,
            from_id=from_id,
            from_name=from_name,
            to_id=to_id,
            sig_type=sig_type,
            payload=payload,
            is_admin=True,
        )

    # --- Super Admin Governance & Telemetry APIs (Privacy-Preserving for E2EE) ---

    def create_managed_room(
        self,
        room_code: str = "",
        locked: bool = False,
        frozen: bool = False,
        description: str = "",
        display_name: str = "",
    ) -> dict[str, Any]:
        with self._lock:
            code = (room_code or "").strip().upper()[:12] or _gen_room_code()
            self._sync_room_from_pg_locked(code, force=(code not in self._rooms))
            if code in self._rooms:
                r = self._rooms[code]
                r["locked"] = bool(locked)
                r["frozen"] = bool(frozen)
                if description:
                    r["description"] = description.strip()[:160]
                if display_name:
                    r["display_name"] = display_name.strip()[:48]
                r["persistent"] = True
                r["updated_at"] = time.time()
            else:
                r = self._new_room_obj(
                    code, locked=locked, frozen=frozen, description=description, persistent=True,
                )
                if display_name:
                    r["display_name"] = display_name.strip()[:48]
                self._rooms[code] = r
            if self._pg_enabled():
                assert self._pg is not None
                self._pg.upsert_room(self._rooms[code])
            self._save_state_locked()
            return self._summarize_room_locked(self._rooms[code])

    def set_room_flags(
        self,
        room_code: str,
        locked: bool | None = None,
        frozen: bool | None = None,
        description: str | None = None,
        display_name: str | None = None,
        client_ip: str = "",
    ) -> dict[str, Any] | None:
        code = (room_code or "").strip().upper()
        with self._lock:
            self._sync_room_from_pg_locked(code, force=True)
            r = self._rooms.get(code)
            if not r:
                return None
            if locked is not None:
                r["locked"] = bool(locked)
            if frozen is not None:
                r["frozen"] = bool(frozen)
            if description is not None:
                r["description"] = description.strip()[:160]
            if display_name is not None:
                r["display_name"] = display_name.strip()[:48]
                if r["display_name"]:
                    r["persistent"] = True
                if code.startswith("WIFI-"):
                    # Backfill /24 and /16 ISP subnets so renamed Wi-Fi rooms survive dynamic IP rotation
                    sample_ip = ""
                    if client_ip and (wifi_room_for_ip(client_ip) == code or not r.get("subnet")):
                        sample_ip = client_ip
                    if not sample_ip:
                        for p in (r.get("peers") or {}).values():
                            if isinstance(p, dict) and p.get("client_ip"):
                                sample_ip = str(p.get("client_ip"))
                                break
                    if sample_ip:
                        sub = ip_subnet_key(sample_ip, 24)
                        sub16 = ip_subnet_key(sample_ip, 16)
                        if sub and not r.get("subnet"):
                            r["subnet"] = sub
                        if sub16 and not r.get("subnet16"):
                            r["subnet16"] = sub16
                self._wifi_resolve_cache.clear()
            r["updated_at"] = time.time()
            if self._pg_enabled():
                assert self._pg is not None
                self._pg.upsert_room(r)
            self._save_state_locked()
            return self._summarize_room_locked(r)

    def delete_room(self, room_code: str, admin_mgr=None) -> dict[str, Any] | None:
        code = (room_code or "").strip().upper()
        with self._lock:
            self._sync_room_from_pg_locked(code, force=True)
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
            if self._pg_enabled():
                assert self._pg is not None
                self._pg.delete_room(code)
            self._save_state_locked()
            return {"code": code, "removed_peers": len(r["peers"]), "removed_files": removed_files}

    def kick_peer(self, room_code: str, client_id: str, reason: str = "Kicked by Super Admin", admin_mgr=None) -> bool:
        code = (room_code or "").strip().upper()
        cid = (client_id or "").strip()
        if not code or not cid:
            return False
        with self._lock:
            self._sync_room_from_pg_locked(code, force=True)
            r = self._rooms.get(code)
            if not r or cid not in r["peers"]:
                return False
            r["peers"].pop(cid, None)
            if self._pg_enabled():
                assert self._pg is not None
                self._pg.delete_peer(code, cid)
            if admin_mgr is not None:
                admin_mgr.mark_kicked(code, cid, reason)
            self._save_state_locked()
            return True

    def kick_everywhere(self, client_id: str = "", client_ip: str = "", reason: str = "Banned by Super Admin", admin_mgr=None) -> int:
        removed = 0
        with self._lock:
            self._sync_all_rooms_from_pg_locked(force=True)
            for code, r in self._rooms.items():
                for cid, p in list(r["peers"].items()):
                    if (client_id and cid == client_id) or (client_ip and p.get("client_ip") == client_ip):
                        r["peers"].pop(cid, None)
                        if self._pg_enabled():
                            assert self._pg is not None
                            self._pg.delete_peer(code, cid)
                        removed += 1
                        if admin_mgr is not None:
                            admin_mgr.mark_kicked(code, cid, reason)
            if removed:
                self._save_state_locked()
        return removed

    def set_peer_role(self, room_code: str, client_id: str, role: str) -> bool:
        code = (room_code or "").strip().upper()
        if role not in ("user", "moderator"):
            return False
        with self._lock:
            self._sync_room_from_pg_locked(code, force=True)
            r = self._rooms.get(code)
            if not r or client_id not in r["peers"]:
                return False
            r["peers"][client_id]["role"] = role
            if self._pg_enabled():
                assert self._pg is not None
                self._pg.upsert_peer(code, client_id, r["peers"][client_id])
            self._save_state_locked()
            return True

    def broadcast_admin_message(self, text: str, room_code: str = "") -> list[str]:
        clean = (text or "").strip()
        if not clean:
            raise ValueError("Broadcast message cannot be empty.")
        delivered_rooms: list[str] = []
        with self._lock:
            if room_code.strip():
                req = room_code.strip().upper()
                self._sync_room_from_pg_locked(req, force=True)
                targets = [req]
            else:
                self._sync_all_rooms_from_pg_locked(force=True)
                targets = list(self._rooms.keys())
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
            info = self._files.get(file_id) or self._load_file_from_pg_locked(file_id, include_chunks=False)
            if not info:
                return None
            room_code = info.get("room", "")
            filename = info.get("filename", "")
            freed = info.get("stored_bytes", 0)
            self._remove_file_locked(file_id)
            if self._pg_enabled() and hasattr(self._pg, "delete_file"):
                assert self._pg is not None
                self._pg.delete_file(file_id)
            r = self._rooms.get(room_code)
            if r:
                del_mids: list[str] = []
                for m in r["messages"]:
                    if m.get("file_id") == file_id:
                        mid = str(m.get("id") or "")
                        self._record_deleted_id_locked(r, mid)
                        if mid:
                            del_mids.append(mid)
                r["messages"] = deque((m for m in r["messages"] if m.get("file_id") != file_id), maxlen=200)
                for cid, dq in list(r.get("dm_threads", {}).items()):
                    for m in dq:
                        if m.get("file_id") == file_id:
                            mid = str(m.get("id") or "")
                            self._record_deleted_id_locked(r, mid)
                            if mid:
                                del_mids.append(mid)
                    r["dm_threads"][cid] = deque((m for m in dq if m.get("file_id") != file_id), maxlen=200)
                for g in r.get("groups", {}).values():
                    for m in g["messages"]:
                        if m.get("file_id") == file_id:
                            mid = str(m.get("id") or "")
                            self._record_deleted_id_locked(r, mid)
                            if mid:
                                del_mids.append(mid)
                    g["messages"] = deque((m for m in g["messages"] if m.get("file_id") != file_id), maxlen=200)
                if self._pg_enabled():
                    assert self._pg is not None
                    for mid in del_mids:
                        self._pg.delete_message(room_code, mid)
                self._save_state_locked()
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
            if self._pg_enabled() and hasattr(self._pg, "purge_files"):
                assert self._pg is not None
                self._pg.purge_files(code)
            return {"removed_files": len(fids), "freed_bytes": max(0, before_bytes - self._total_file_bytes)}

    def _count_room_messages_locked(self, r: dict[str, Any]) -> int:
        cnt = len(r.get("messages", []))
        cnt += sum(len(dq) for dq in r.get("dm_threads", {}).values())
        cnt += sum(len(g.get("messages", [])) for g in r.get("groups", {}).values())
        return cnt

    def _is_pseudo_meeting_room(self, code: str, r: dict[str, Any]) -> bool:
        return code.startswith("MEET-") and not r.get("peers") and not r.get("groups") and not r.get("dm_threads")

    def _summarize_room_locked(self, r: dict[str, Any], admin_room: str = "", admin_ip: str = "") -> dict[str, Any]:
        now = time.time()
        code = r["code"]
        peers = r.get("peers", {})
        online_peers = sum(1 for p in peers.values() if (now - p.get("last_seen_ts", 0)) <= PEER_STALE_SECONDS)
        room_files = [f for f in self._files.values() if f.get("room") == code]
        mem_bytes = sum(f.get("stored_bytes", 0) for f in room_files)
        peer_ips = sorted({str(p.get("client_ip") or "").strip() for p in peers.values() if p.get("client_ip")})
        is_admin_net = bool(
            (admin_room and code == admin_room)
            or (admin_ip and admin_ip in peer_ips)
        )
        return {
            "code": code,
            "display_name": r.get("display_name", ""),
            "description": r.get("description", ""),
            "locked": bool(r.get("locked", False)),
            "frozen": bool(r.get("frozen", False)),
            "persistent": bool(r.get("persistent", False)),
            "peer_count": len(peers),
            "online_peers": online_peers,
            "peer_ips": peer_ips[:6],
            "is_admin_network": is_admin_net,
            "dm_thread_count": len(r.get("dm_threads", {})),
            "group_count": len(r.get("groups", {})),
            "message_count": self._count_room_messages_locked(r),
            "file_count": len(room_files),
            "memory_bytes": mem_bytes,
            "created_ts": r.get("created_ts", ""),
            "updated_at": r.get("updated_at", 0.0),
        }

    def list_all_rooms(self, admin_mgr=None, admin_room: str = "", admin_ip: str = "") -> list[dict[str, Any]]:
        with self._lock:
            self._sync_all_rooms_from_pg_locked(force=True)
            self._prune_locked(admin_mgr)
            rooms = [
                self._summarize_room_locked(r, admin_room=admin_room, admin_ip=admin_ip)
                for code, r in self._rooms.items()
                if not self._is_pseudo_meeting_room(code, r)
            ]
            return sorted(rooms, key=lambda x: (not x["is_admin_network"], -x["updated_at"]))

    def resolve_wifi_room_with_name(self, pub_ip: str) -> tuple[str, str]:
        """Ultra-fast (1-query, 15s cached) auto-Wi-Fi resolver; never runs N+1 room snapshots."""
        exact = wifi_room_for_ip(pub_ip)
        if not exact:
            return "", ""
        now_m = time.monotonic()
        cached = self._wifi_resolve_cache.get(pub_ip)
        if cached and (now_m - cached[0]) < 15.0:
            return cached[1], cached[2]
        sub = ip_subnet_key(pub_ip, 24)
        sub16 = ip_subnet_key(pub_ip, 16)
        with self._lock:
            r_exact = self._rooms.get(exact)
            if r_exact and r_exact.get("display_name"):
                res = (exact, str(r_exact.get("display_name") or ""))
                self._wifi_resolve_cache[pub_ip] = (now_m, res[0], res[1])
                return res
            if self._pg_enabled() and hasattr(self._pg, "get_room_meta_fast"):
                assert self._pg is not None
                meta = self._pg.get_room_meta_fast(exact)
                if meta and meta.get("display_name"):
                    res = (exact, str(meta.get("display_name") or ""))
                    self._wifi_resolve_cache[pub_ip] = (now_m, res[0], res[1])
                    return res
                if (sub or sub16) and hasattr(self._pg, "find_named_wifi_room_by_subnet"):
                    found = self._pg.find_named_wifi_room_by_subnet(sub, sub16)
                    if found:
                        self._wifi_resolve_cache[pub_ip] = (now_m, found[0], found[1])
                        return found
            elif sub or sub16:
                best_code = ""
                best_name = ""
                best_ts = -1.0
                for code, r in self._rooms.items():
                    if not code.startswith("WIFI-") or not r.get("display_name"):
                        continue
                    r_sub = str(r.get("subnet") or "")
                    r_sub16 = str(r.get("subnet16") or "")
                    if not r_sub:
                        for p in (r.get("peers") or {}).values():
                            pip = str(p.get("client_ip") or "")
                            if pip:
                                r_sub = ip_subnet_key(pip, 24)
                                r_sub16 = ip_subnet_key(pip, 16)
                                r["subnet"] = r_sub
                                r["subnet16"] = r_sub16
                                break
                    matched = (sub and r_sub == sub) or (sub16 and r_sub16 == sub16)
                    if matched and float(r.get("updated_at", 0.0)) > best_ts:
                        best_ts = float(r.get("updated_at", 0.0))
                        best_code = code
                        best_name = str(r.get("display_name") or "")
                if best_code:
                    self._wifi_resolve_cache[pub_ip] = (now_m, best_code, best_name)
                    return best_code, best_name
        self._wifi_resolve_cache[pub_ip] = (now_m, exact, "")
        return exact, ""

    def resolve_wifi_room(self, pub_ip: str) -> str:
        code, _ = self.resolve_wifi_room_with_name(pub_ip)
        return code

    def get_room_display_name(self, room_code: str) -> str:
        code = (room_code or "").strip().upper()[:12]
        if not code:
            return ""
        with self._lock:
            r = self._rooms.get(code)
            if r is None:
                self._sync_room_from_pg_locked(code)
                r = self._rooms.get(code)
            return str(r.get("display_name", "")) if r else ""

    def list_available_rooms(
        self,
        current_room: str = "",
        detected_room: str = "",
        admin_mgr=None,
    ) -> list[dict[str, Any]]:
        """Return active, joinable Wi-Fi/network rooms for the Switch Wi-Fi modal (no sensitive peer IPs)."""
        cur_code = (current_room or "").strip().upper()[:12]
        det_code = (detected_room or "").strip().upper()[:12]
        with self._lock:
            self._sync_all_rooms_from_pg_locked(force=True)
            self._prune_locked(admin_mgr)
            now = time.time()
            out: list[dict[str, Any]] = []
            seen: set[str] = set()
            for code, r in self._rooms.items():
                if self._is_pseudo_meeting_room(code, r):
                    continue
                is_cur = bool(cur_code and code == cur_code)
                is_det = bool(det_code and code == det_code)
                peers = r.get("peers", {})
                online_peers = sum(1 for p in peers.values() if (now - p.get("last_seen_ts", 0)) <= PEER_STALE_SECONDS)
                # Hide locked rooms unless user is already in them or it's their detected Wi-Fi
                if r.get("locked") and not is_cur and not is_det:
                    continue
                seen.add(code)
                out.append({
                    "code": code,
                    "display_name": r.get("display_name", ""),
                    "description": r.get("description", ""),
                    "online_peers": online_peers,
                    "peer_count": len(peers),
                    "locked": bool(r.get("locked", False)),
                    "is_current": is_cur,
                    "is_detected_wifi": is_det,
                    "updated_at": float(r.get("updated_at", 0.0)),
                })
            if det_code and det_code not in seen:
                out.append({
                    "code": det_code,
                    "display_name": "",
                    "description": "Your current detected Wi-Fi network",
                    "online_peers": 0,
                    "peer_count": 0,
                    "locked": False,
                    "is_current": bool(cur_code and det_code == cur_code),
                    "is_detected_wifi": True,
                    "updated_at": now,
                })
            out.sort(key=lambda x: (not x["is_detected_wifi"], not x["is_current"], -x["online_peers"], -x["updated_at"]))
            return out

    def list_all_groups(self, admin_mgr=None) -> list[dict[str, Any]]:
        with self._lock:
            self._sync_all_rooms_from_pg_locked()
            self._prune_locked(admin_mgr)
            out: list[dict[str, Any]] = []
            for code, r in self._rooms.items():
                for g in r.get("groups", {}).values():
                    out.append({
                        "id": g["id"],
                        "room": code,
                        "name": g["name"],
                        "description": g.get("description", ""),
                        "member_count": len(g.get("members", {})),
                        "message_count": len(g.get("messages", [])),
                        "key_version": int(g.get("key_version", 1)),
                        "only_admins_send": bool(g.get("settings", {}).get("only_admins_send")),
                        "created_ts": g.get("created_ts", ""),
                        "updated_at": g.get("updated_at", 0.0),
                    })
            return sorted(out, key=lambda x: x["updated_at"], reverse=True)

    def get_room_detail(self, room_code: str, admin_mgr=None) -> dict[str, Any] | None:
        code = (room_code or "").strip().upper()
        with self._lock:
            self._sync_room_from_pg_locked(code, force=True)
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
                    "e2ee_ready": bool(p.get("pub_key_jwk")),
                    "last_seen": p.get("last_seen", ""),
                })
            files = [
                {
                    "id": f["id"],
                    "filename": "Encrypted File" if f.get("e2ee_file") else f["filename"],
                    "size_bytes": f["stored_bytes"],
                    "mime": f["mime"],
                    "e2ee_file": bool(f.get("e2ee_file")),
                    "sender_id": f["sender_id"],
                    "sender_name": f["sender_name"],
                    "created_ts": f.get("created_ts", ""),
                    "download_url": f"/api/cloud/download/{f['id']}",
                }
                for f in self._files.values()
                if f.get("room") == code
            ]
            # Collect metadata-safe message view (E2EE messages show protected badge, never ciphertext blob)
            all_msgs: list[dict[str, Any]] = []
            for m in list(r["messages"]):
                all_msgs.append(m)
            for dq in r.get("dm_threads", {}).values():
                for m in dq:
                    all_msgs.append({
                        "id": m["id"],
                        "kind": m.get("kind", "text"),
                        "conv_type": "dm",
                        "sender_id": m.get("sender_id", ""),
                        "sender_name": m.get("sender_name", ""),
                        "ts": m.get("ts", ""),
                        "e2ee_protected": bool(m.get("e2ee")),
                        "text": "[End-to-End Encrypted DM]" if m.get("e2ee") else m.get("text", ""),
                    })
            for g in r.get("groups", {}).values():
                for m in g.get("messages", []):
                    all_msgs.append({
                        "id": m["id"],
                        "kind": m.get("kind", "text"),
                        "conv_type": f"group:{g['name']}",
                        "sender_id": m.get("sender_id", ""),
                        "sender_name": m.get("sender_name", ""),
                        "ts": m.get("ts", ""),
                        "e2ee_protected": bool(m.get("e2ee")),
                        "text": f"[End-to-End Encrypted Group: {g['name']}]" if m.get("e2ee") else m.get("text", ""),
                    })
            groups = [
                {
                    "id": g["id"],
                    "name": g["name"],
                    "member_count": len(g["members"]),
                    "message_count": len(g["messages"]),
                    "key_version": int(g.get("key_version", 1)),
                }
                for g in r.get("groups", {}).values()
            ]
            return {
                **self._summarize_room_locked(r),
                "peers": peers,
                "groups": groups,
                "messages": all_msgs,
                "files": files,
            }

    def list_all_users(self, admin_mgr=None) -> list[dict[str, Any]]:
        with self._lock:
            self._sync_all_rooms_from_pg_locked()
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
                        "e2ee_ready": bool(p.get("pub_key_jwk")),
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
                    "filename": "Encrypted File" if f.get("e2ee_file") else f["filename"],
                    "size_bytes": f["stored_bytes"],
                    "mime": f["mime"],
                    "e2ee_file": bool(f.get("e2ee_file")),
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
            self._sync_all_rooms_from_pg_locked()
            self._prune_locked(admin_mgr)
            now = time.time()
            _, max_mem, _, _, _ = self._limits(admin_mgr)
            total_peers = 0
            online_peers = 0
            total_msgs = 0
            total_groups = 0
            total_dm_threads = 0
            locked_rooms = 0
            frozen_rooms = 0
            rtc_signals = 0
            real_rooms = {code: r for code, r in self._rooms.items() if not self._is_pseudo_meeting_room(code, r)}
            for r in real_rooms.values():
                peers = r.get("peers", {})
                total_peers += len(peers)
                online_peers += sum(1 for p in peers.values() if (now - p.get("last_seen_ts", 0)) <= PEER_STALE_SECONDS)
                total_msgs += self._count_room_messages_locked(r)
                total_groups += len(r.get("groups", {}))
                total_dm_threads += len(r.get("dm_threads", {}))
                if r.get("locked"):
                    locked_rooms += 1
                if r.get("frozen"):
                    frozen_rooms += 1
                rtc_signals += len(r.get("rtc_signals", []))
            return {
                "room_count": len(real_rooms),
                "group_count": total_groups,
                "dm_thread_count": total_dm_threads,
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

    # --- Gmail-Linked Encrypted Chat Backups (Neon Postgres + In-Memory Fallback) ---

    @staticmethod
    def _normalize_backup_email(email: str) -> str:
        clean = (email or "").strip().lower()
        if not clean or len(clean) > 160 or not re.match(r"^[a-z0-9._%+\-]+@[a-z0-9.\-]+\.[a-z]{2,}$", clean):
            raise ValueError("Please enter a valid Gmail / email address (e.g. name@gmail.com).")
        return clean

    @staticmethod
    def _hash_backup_pin(pin: str, salt_hex: str | None = None) -> tuple[str, str]:
        salt = bytes.fromhex(salt_hex) if salt_hex else secrets.token_bytes(16)
        dk = hashlib.pbkdf2_hmac("sha256", (pin or "").encode("utf-8"), salt, 120_000)
        return salt.hex(), dk.hex()

    def _verify_backup_pin(self, stored_meta: dict[str, Any], pin: str) -> bool:
        salt_hex = str(stored_meta.get("pin_salt") or "")
        expected = str(stored_meta.get("pin_hash") or "")
        if not salt_hex or not expected:
            return False
        _, actual = self._hash_backup_pin(pin, salt_hex)
        return hmac.compare_digest(actual, expected)

    def _check_backup_rate_limit_locked(self, ip: str) -> None:
        key = ip or "unknown"
        now = time.time()
        q = self._backup_failures.get(key)
        if not q:
            return
        while q and now - q[0] > 900.0:
            q.popleft()
        if len(q) >= 8:
            raise PolicyError("Too many wrong backup PIN attempts. Please wait 15 minutes.", 429)

    def _record_backup_failure_locked(self, ip: str) -> None:
        key = ip or "unknown"
        q = self._backup_failures.setdefault(key, deque())
        q.append(time.time())

    @staticmethod
    def _public_backup_meta(meta: dict[str, Any]) -> dict[str, Any]:
        return {
            "display_name": str(meta.get("display_name") or ""),
            "room_code": str(meta.get("room_code") or ""),
            "dm_count": int(meta.get("dm_count") or 0),
            "group_count": int(meta.get("group_count") or 0),
            "message_count": int(meta.get("message_count") or 0),
            "size_kb": float(meta.get("size_kb") or 0.0),
            "encrypted": bool(meta.get("encrypted", True)),
            "updated_ts": str(meta.get("updated_ts") or ""),
            "device_type": str(meta.get("device_type") or ""),
            "backup_version": int(meta.get("backup_version") or 1),
        }

    def save_chat_backup(
        self,
        email: str,
        backup_pin: str,
        payload_enc: dict[str, Any],
        meta: dict[str, Any] | None = None,
        client_ip: str = "",
        force_overwrite: bool = False,
    ) -> dict[str, Any]:
        clean_email = self._normalize_backup_email(email)
        pin = (backup_pin or "").strip()
        if len(pin) < 4 or len(pin) > 128:
            raise ValueError("Backup PIN / password must be at least 4 characters.")
        if not isinstance(payload_enc, dict) or not payload_enc.get("ct") or not payload_enc.get("iv") or not payload_enc.get("salt"):
            raise ValueError("Encrypted backup payload (salt, iv, ct) is required.")
        raw_len = len(str(payload_enc.get("ct") or ""))
        if raw_len > 3_800_000:
            raise ValueError("Chat backup payload exceeds 3.5 MB limit.")

        with self._lock:
            self._check_backup_rate_limit_locked(client_ip)
            existing = self._pg.load_chat_backup_meta(clean_email) if self._pg_enabled() else self._backups.get(clean_email)
            if existing:
                existing_meta = existing.get("meta") or {}
                if existing_meta.get("pin_hash") and not self._verify_backup_pin(existing_meta, pin):
                    self._record_backup_failure_locked(client_ip)
                    raise PolicyError(
                        "A backup already exists for this Gmail with a different PIN. Enter the original PIN to update or delete it first.",
                        403,
                    )

            salt_hex, pin_hash = self._hash_backup_pin(pin)
            in_meta = meta if isinstance(meta, dict) else {}
            now = time.time()
            full_meta = {
                "display_name": str(in_meta.get("display_name") or "")[:40],
                "room_code": str(in_meta.get("room_code") or "")[:16],
                "dm_count": max(0, int(in_meta.get("dm_count") or 0)),
                "group_count": max(0, int(in_meta.get("group_count") or 0)),
                "message_count": max(0, int(in_meta.get("message_count") or 0)),
                "size_kb": round(raw_len / 1024.0, 1),
                "encrypted": True,
                "updated_ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                "device_type": str(in_meta.get("device_type") or "")[:16],
                "backup_version": 1,
                "pin_salt": salt_hex,
                "pin_hash": pin_hash,
            }
            stored_payload = {
                "v": int(payload_enc.get("v") or 1),
                "alg": str(payload_enc.get("alg") or "PBKDF2-AES256GCM"),
                "iter": int(payload_enc.get("iter") or 120000),
                "salt": str(payload_enc["salt"]),
                "iv": str(payload_enc["iv"]),
                "ct": str(payload_enc["ct"]),
            }
            self._backups[clean_email] = {
                "email": clean_email,
                "backup_data": stored_payload,
                "meta": full_meta,
                "updated_at": now,
            }
            storage = "memory"
            if self._pg_enabled():
                assert self._pg is not None
                if self._pg.save_chat_backup(clean_email, stored_payload, full_meta):
                    storage = "neon_postgres"
            self._backup_failures.pop(client_ip or "unknown", None)
            return {
                "ok": True,
                "email": clean_email,
                "storage": storage,
                "meta": self._public_backup_meta(full_meta),
            }

    def get_chat_backup_info(self, email: str) -> dict[str, Any]:
        clean_email = self._normalize_backup_email(email)
        with self._lock:
            rec = self._pg.load_chat_backup_meta(clean_email) if self._pg_enabled() else self._backups.get(clean_email)
            storage = "neon_postgres" if self._pg_enabled() else "memory"
            if not rec:
                return {"ok": True, "exists": False, "email": clean_email, "storage": storage, "meta": None}
            return {
                "ok": True,
                "exists": True,
                "email": clean_email,
                "storage": storage,
                "meta": self._public_backup_meta(rec.get("meta") or {}),
            }

    def restore_chat_backup(self, email: str, backup_pin: str, client_ip: str = "") -> dict[str, Any]:
        clean_email = self._normalize_backup_email(email)
        pin = (backup_pin or "").strip()
        if not pin:
            raise ValueError("Backup PIN / password is required.")
        with self._lock:
            self._check_backup_rate_limit_locked(client_ip)
            rec = self._pg.load_chat_backup(clean_email) if self._pg_enabled() else self._backups.get(clean_email)
            if not rec:
                raise KeyError("No cloud backup found for this Gmail address.")
            if not self._verify_backup_pin(rec.get("meta") or {}, pin):
                self._record_backup_failure_locked(client_ip)
                raise PolicyError("Incorrect Backup PIN / password.", 403)
            self._backup_failures.pop(client_ip or "unknown", None)
            return {
                "ok": True,
                "email": clean_email,
                "storage": "neon_postgres" if self._pg_enabled() else "memory",
                "payload_enc": rec["backup_data"],
                "meta": self._public_backup_meta(rec.get("meta") or {}),
            }

    def delete_chat_backup(self, email: str, backup_pin: str, client_ip: str = "") -> dict[str, Any]:
        clean_email = self._normalize_backup_email(email)
        pin = (backup_pin or "").strip()
        if not pin:
            raise ValueError("Backup PIN / password is required.")
        with self._lock:
            self._check_backup_rate_limit_locked(client_ip)
            rec = self._pg.load_chat_backup_meta(clean_email) if self._pg_enabled() else self._backups.get(clean_email)
            if not rec:
                raise KeyError("No cloud backup found for this Gmail address.")
            if not self._verify_backup_pin(rec.get("meta") or {}, pin):
                self._record_backup_failure_locked(client_ip)
                raise PolicyError("Incorrect Backup PIN / password.", 403)
            self._backups.pop(clean_email, None)
            if self._pg_enabled():
                assert self._pg is not None
                self._pg.delete_chat_backup(clean_email)
            self._backup_failures.pop(client_ip or "unknown", None)
            return {"ok": True, "email": clean_email, "deleted": True}

    # --- WhatsApp-Style 24-Hour Status Updates with Strict Audience Privacy ---

    def _sync_statuses_from_pg_locked(self, room_code: str, force: bool = False) -> None:
        if not self._pg_enabled() or not room_code or not hasattr(self._pg, "load_active_statuses"):
            return
        code = room_code.strip().upper()
        now_m = time.monotonic()
        if not force and code in self._statuses and (now_m - self._pg_statuses_sync.get(code, 0.0)) < 3.5:
            return
        self._pg_statuses_sync[code] = now_m
        assert self._pg is not None
        rows = self._pg.load_active_statuses(code, time.time())
        self._statuses[code] = {r["id"]: r for r in rows if isinstance(r, dict) and r.get("id")}

    def _prune_expired_statuses_locked(self, room_code: str) -> None:
        bucket = self._statuses.get(room_code)
        if not bucket:
            return
        now = time.time()
        expired = [sid for sid, st in bucket.items() if float(st.get("expires_at", 0.0)) <= now]
        for sid in expired:
            bucket.pop(sid, None)

    @staticmethod
    def _status_visible_to(st: dict[str, Any], viewer_id: str, now: float) -> bool:
        if float(st.get("expires_at", 0.0)) <= now:
            return False
        owner_id = str(st.get("owner_id") or "")
        if viewer_id and viewer_id == owner_id:
            return True
        if not viewer_id:
            return False
        mode = str(st.get("privacy_mode") or "all")
        if mode == "only":
            return viewer_id in set(st.get("allowed_ids") or [])
        if mode == "except":
            return viewer_id not in set(st.get("excluded_ids") or [])
        return True  # "all"

    def _serialize_status_for_viewer_locked(self, st: dict[str, Any], viewer_id: str, room: dict[str, Any] | None) -> dict[str, Any]:
        owner_id = str(st.get("owner_id") or "")
        is_mine = bool(viewer_id and viewer_id == owner_id)
        peer_info = (room or {}).get("peers", {}).get(owner_id, {})
        owner_name = peer_info.get("hostname") or st.get("owner_name") or owner_id
        owner_avatar = peer_info.get("avatar_url") or st.get("owner_avatar") or ""
        viewers_map = st.get("viewers") if isinstance(st.get("viewers"), dict) else {}
        base = {
            "id": st["id"],
            "room": st["room"],
            "owner_id": owner_id,
            "owner_name": owner_name,
            "owner_avatar": owner_avatar,
            "kind": st.get("kind", "text"),
            "text": st.get("text", ""),
            "media_url": st.get("media_url", ""),
            "media_mime": st.get("media_mime", ""),
            "media_dur": float(st.get("media_dur", 0.0) or 0.0),
            "media_file_id": st.get("media_file_id", ""),
            "bg_color": st.get("bg_color", "#008069"),
            "created_at": float(st.get("created_at", 0.0)),
            "created_ts": st.get("created_ts", ""),
            "expires_at": float(st.get("expires_at", 0.0)),
            "is_mine": is_mine,
            "viewed_by_me": is_mine or (viewer_id in viewers_map),
        }
        # Strict privacy: ONLY the owner sees audience rules and viewer list!
        if is_mine:
            viewers_list = sorted(
                viewers_map.values(),
                key=lambda v: float(v.get("viewed_at", 0.0)),
                reverse=True,
            )
            base["privacy_mode"] = str(st.get("privacy_mode") or "all")
            base["allowed_ids"] = list(st.get("allowed_ids") or [])
            base["excluded_ids"] = list(st.get("excluded_ids") or [])
            base["view_count"] = len(viewers_list)
            base["viewers"] = viewers_list
        return base

    def _list_statuses_for_viewer_locked(self, room_code: str, viewer_id: str) -> list[dict[str, Any]]:
        code = (room_code or "").strip().upper()
        if not code or not viewer_id:
            return []
        self._sync_statuses_from_pg_locked(code)
        self._prune_expired_statuses_locked(code)
        bucket = self._statuses.get(code) or {}
        room = self._rooms.get(code)
        now = time.time()
        out = [
            self._serialize_status_for_viewer_locked(st, viewer_id, room)
            for st in bucket.values()
            if self._status_visible_to(st, viewer_id, now)
        ]
        out.sort(key=lambda x: float(x.get("created_at", 0.0)))
        return out

    def create_status(
        self,
        room_code: str,
        owner_id: str,
        owner_name: str = "Device",
        owner_avatar: str = "",
        kind: str = "text",
        text: str = "",
        media_url: str = "",
        media_mime: str = "",
        media_dur: float = 0.0,
        media_file_id: str = "",
        bg_color: str = "#008069",
        privacy_mode: str = "all",
        allowed_ids: list[str] | None = None,
        excluded_ids: list[str] | None = None,
        ttl_seconds: float = STATUS_TTL_SECONDS,
        client_ip: str = "",
        admin_mgr=None,
        is_admin: bool = False,
    ) -> dict[str, Any]:
        code = (room_code or "").strip().upper()[:12]
        oid = (owner_id or "").strip()
        if not code or not oid:
            raise ValueError("room and client_id are required.")
        mode = (privacy_mode or "all").strip().lower()
        if mode not in ("all", "except", "only"):
            mode = "all"
        clean_text = (text or "").strip()[:500]
        clean_media = sanitize_status_media_url(media_url) if media_url else ""
        raw_kind = (kind or "text").strip().lower()
        if raw_kind == "video":
            clean_kind = "video"
        elif raw_kind == "image" or clean_media:
            clean_kind = "image"
        else:
            clean_kind = "text"
        if clean_kind in ("image", "video") and not clean_media:
            raise ValueError("Valid media is required for photo or video status.")
        if clean_kind == "text" and not clean_text:
            raise ValueError("Status text cannot be empty.")
        clean_mime = str(media_mime or "").strip()[:80]
        clean_file_id = str(media_file_id or "").strip()[:32]
        clean_dur = max(0.0, min(300.0, float(media_dur or 0.0)))
        clean_bg = str(bg_color or "#008069").strip()[:40]
        if not re.match(r"^[#a-zA-Z0-9(),.\s%-]+$", clean_bg):
            clean_bg = "#008069"

        with self._lock:
            if not is_admin and admin_mgr is not None:
                pol = admin_mgr.get_policies()
                if pol.get("maintenance_mode"):
                    raise PolicyError(pol.get("maintenance_message") or "Maintenance mode is active.", 503)
                ban = admin_mgr.check_banned(oid, client_ip)
                if ban:
                    raise PolicyError(f"You are banned: {ban.get('reason', 'Access denied')}", 403)
                mute = admin_mgr.is_muted(oid)
                if mute:
                    raise PolicyError(f"You are muted: {mute.get('reason', 'Muted by Super Admin')}", 403)

            room = self._get_or_create_room_locked(code)
            peer = room["peers"].get(oid, {})
            now = time.time()
            ttl = max(60.0, min(STATUS_TTL_SECONDS, float(ttl_seconds or STATUS_TTL_SECONDS)))
            allowed_clean = sorted({str(x).strip() for x in (allowed_ids or []) if str(x).strip() and str(x).strip() != oid})
            excluded_clean = sorted({str(x).strip() for x in (excluded_ids or []) if str(x).strip() and str(x).strip() != oid})

            sid = "st_" + uuid.uuid4().hex[:12]
            st = {
                "id": sid,
                "room": code,
                "owner_id": oid,
                "owner_name": (peer.get("hostname") or owner_name or "Device").strip()[:40],
                "owner_avatar": peer.get("avatar_url") or sanitize_avatar_url(owner_avatar),
                "kind": clean_kind,
                "text": clean_text,
                "media_url": clean_media,
                "media_mime": clean_mime,
                "media_dur": clean_dur,
                "media_file_id": clean_file_id,
                "bg_color": clean_bg,
                "privacy_mode": mode,
                "allowed_ids": allowed_clean if mode == "only" else [],
                "excluded_ids": excluded_clean if mode == "except" else [],
                "created_at": now,
                "created_ts": time.strftime("%H:%M"),
                "expires_at": now + ttl,
                "viewers": {},
            }
            self._statuses.setdefault(code, {})[sid] = st
            if self._pg_enabled() and hasattr(self._pg, "upsert_status"):
                assert self._pg is not None
                self._pg.upsert_status(code, st)
            return self._serialize_status_for_viewer_locked(st, oid, room)

    def list_statuses_for_viewer(self, room_code: str, viewer_id: str) -> list[dict[str, Any]]:
        with self._lock:
            return self._list_statuses_for_viewer_locked(room_code, viewer_id)

    def mark_status_viewed(
        self,
        room_code: str,
        status_id: str,
        viewer_id: str,
        viewer_name: str = "",
        viewer_avatar: str = "",
    ) -> dict[str, Any]:
        code = (room_code or "").strip().upper()
        vid = (viewer_id or "").strip()
        if not code or not status_id or not vid:
            raise ValueError("room, status_id, and client_id are required.")
        with self._lock:
            self._sync_statuses_from_pg_locked(code, force=(status_id not in (self._statuses.get(code) or {})))
            self._prune_expired_statuses_locked(code)
            st = (self._statuses.get(code) or {}).get(status_id)
            if not st:
                raise KeyError("Status not found or expired.")
            if not self._status_visible_to(st, vid, time.time()):
                raise PolicyError("You do not have permission to view this status.", 403)
            if vid != st.get("owner_id"):
                room = self._rooms.get(code) or {}
                p = room.get("peers", {}).get(vid, {})
                vmap = st.setdefault("viewers", {})
                vmap[vid] = {
                    "client_id": vid,
                    "name": (p.get("hostname") or viewer_name or vid)[:40],
                    "avatar_url": p.get("avatar_url") or sanitize_avatar_url(viewer_avatar),
                    "viewed_at": time.time(),
                    "viewed_ts": time.strftime("%H:%M"),
                }
                if self._pg_enabled() and hasattr(self._pg, "upsert_status"):
                    assert self._pg is not None
                    self._pg.upsert_status(code, st)
            return {"ok": True, "status_id": status_id}

    def delete_status(self, room_code: str, status_id: str, actor_id: str, is_super_admin: bool = False) -> bool:
        code = (room_code or "").strip().upper()
        aid = (actor_id or "").strip()
        if not code or not status_id:
            return False
        with self._lock:
            self._sync_statuses_from_pg_locked(code, force=True)
            bucket = self._statuses.get(code) or {}
            st = bucket.get(status_id)
            if not st:
                return False
            if not is_super_admin and st.get("owner_id") != aid:
                raise PolicyError("You can only delete your own status.", 403)
            bucket.pop(status_id, None)
            mfid = str(st.get("media_file_id") or "").strip()
            if mfid:
                self._remove_file_locked(mfid)
                if self._pg_enabled() and hasattr(self._pg, "delete_file"):
                    assert self._pg is not None
                    self._pg.delete_file(mfid)
            if self._pg_enabled() and hasattr(self._pg, "delete_status"):
                assert self._pg is not None
                self._pg.delete_status(status_id)
            return True


_DEFAULT_CLOUD_STATE_FILE = (
    os.environ.get("LANSHARE_CLOUD_STATE_FILE", "").strip()
    or (os.path.join(tempfile.gettempdir(), "lanshare_cloud_hub_state.json") if os.environ.get("VERCEL") else "")
)

_USE_PG_DEFAULT = bool(os.environ.get("VERCEL") or os.environ.get("LANSHARE_CLOUD"))
CLOUD_HUB = InMemoryCloudHub(state_file=_DEFAULT_CLOUD_STATE_FILE or None, use_pg=_USE_PG_DEFAULT)
