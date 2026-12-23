"""Super Admin authentication, global policies, bans, audit logging, and permissions for LANShare.

Designed to work cleanly in both Vercel Cloud Mode (stateless HMAC-SHA256 tokens so sessions
survive serverless cold starts / multiple instances) and Local Desktop/LAN Mode.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import tempfile
import threading
import time
import uuid
from collections import deque
from pathlib import Path
from typing import Any

from lanshare.neon_store import NeonPostgresStore, get_shared_pg_store

DEFAULT_ADMIN_USER = os.environ.get("LANSHARE_SUPERADMIN_USER", "ls_root_9x4k").strip() or "ls_root_9x4k"
DEFAULT_ADMIN_PASSWORD = os.environ.get("LANSHARE_SUPERADMIN_PASSWORD", "K9#vQ4!mZ7@xR2$pL8&wT5")
ADMIN_PORTAL_PATH = "/" + os.environ.get("LANSHARE_ADMIN_PATH", "portal/ls-ctrl-8f4k9m2x7q").strip().strip("/")
ADMIN_API_PREFIX = "/" + os.environ.get("LANSHARE_ADMIN_API_PREFIX", "_ops/x9k4v7m2").strip().strip("/")
TOKEN_TTL_SECONDS = int(os.environ.get("LANSHARE_SUPERADMIN_TTL", str(12 * 3600)))

LOGIN_MAX_FAILURES = 5
LOGIN_WINDOW_SECONDS = 900.0

SUPER_ADMIN_CAPABILITIES: list[dict[str, Any]] = [
    {
        "domain": "System Governance & Policies",
        "scope": "Global (All Rooms & Users)",
        "capabilities": [
            "Toggle Maintenance Mode with custom notice (blocks non-admin traffic)",
            "Enable or disable File Uploads, Voice Notes, Video/Screen Calls, and New Room Creation",
            "Configure Max File Size (MB), Total Memory Cap (MB), Max Peers per Room, Room TTL, and Message Rate Limits",
            "Publish or clear live Global Announcement banners visible to every connected client",
        ],
        "responsibilities": [
            "Maintain platform availability, resource health, and memory safety under load",
            "Communicate planned maintenance or policy changes clearly via announcements",
        ],
    },
    {
        "domain": "Room Lifecycle & Moderation",
        "scope": "Any Active Room",
        "capabilities": [
            "Inspect all active rooms, member rosters, messages, and shared files",
            "Create managed rooms with optional lock or read-only status",
            "Lock/Unlock rooms to block or allow new joins",
            "Freeze/Unfreeze rooms (read-only mode) during incidents or announcements",
            "Broadcast official [SUPER ADMIN] notices to a specific room or all rooms at once",
            "Clear room chat history, purge room files, or permanently destroy a room",
        ],
        "responsibilities": [
            "Prevent room abuse, spam, or unauthorized access to sensitive sessions",
            "Keep active collaboration rooms orderly without disrupting legitimate transfers",
        ],
    },
    {
        "domain": "User Access & Moderation",
        "scope": "All Connected Devices & IPs",
        "capabilities": [
            "Monitor all online and recent devices across rooms with IP and device type",
            "Promote or demote Room Moderators",
            "Mute or unmute disruptive users (blocks messaging & voice notes while preserving read access)",
            "Kick users immediately from any room",
            "Ban or unban users by Client ID or IP address with mandatory reason logging",
        ],
        "responsibilities": [
            "Enforce fair usage and respond rapidly to abusive or unauthorized participants",
            "Document clear reasons for kicks and bans to maintain accountability",
        ],
    },
    {
        "domain": "Storage & Content Control",
        "scope": "All Relayed Files & Messages",
        "capabilities": [
            "Audit every relayed file across all rooms (name, size, MIME, uploader, room)",
            "Download/inspect or immediately delete any uploaded file and reclaim memory",
            "Delete individual violating messages in any room",
            "Run one-click Expired Cleanup or Emergency Full Storage Purge",
        ],
        "responsibilities": [
            "Remove prohibited or oversized content promptly",
            "Prevent memory exhaustion in cloud serverless / shared RAM environments",
        ],
    },
    {
        "domain": "Security & Auditability",
        "scope": "Super Admin Console & API",
        "capabilities": [
            "Rotate Super Admin password securely (PBKDF2-HMAC-SHA256 salted hash)",
            "Stateless HMAC-SHA256 signed sessions with token revocation on logout",
            "Brute-force login rate limiting per IP address",
            "Review, search, filter, and export the chronological Super Admin Audit Log",
        ],
        "responsibilities": [
            "Rotate default credentials via Vercel environment variables in production",
            "Review audit trails periodically to verify administrative integrity",
        ],
    },
]


def _b64u_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64u_decode(text: str) -> bytes:
    pad = "=" * (-len(text) % 4)
    return base64.urlsafe_b64decode(text + pad)


def _hash_password(password: str, salt: bytes | None = None) -> str:
    s = salt if salt is not None else secrets.token_bytes(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), s, 120_000)
    return f"pbkdf2_sha256${_b64u_encode(s)}${_b64u_encode(dk)}"


def _verify_password(password: str, stored_hash: str) -> bool:
    try:
        scheme, s_b64, dk_b64 = stored_hash.split("$", 2)
        if scheme != "pbkdf2_sha256":
            return False
        salt = _b64u_decode(s_b64)
        expected = _b64u_decode(dk_b64)
        actual = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, 120_000)
        return hmac.compare_digest(actual, expected)
    except Exception:  # noqa: BLE001
        return False


def _default_signing_secret() -> bytes:
    env_sec = os.environ.get("LANSHARE_SUPERADMIN_SECRET", "").strip()
    if env_sec:
        return env_sec.encode("utf-8")
    # Deterministic fallback across Vercel cold starts derived from configured credentials
    seed = f"lanshare-sa-v1:{DEFAULT_ADMIN_USER}:{DEFAULT_ADMIN_PASSWORD}".encode("utf-8")
    return hashlib.sha256(seed).digest()


def _default_policies() -> dict[str, Any]:
    return {
        "maintenance_mode": False,
        "maintenance_message": "LANShare is undergoing scheduled maintenance. Please try again shortly.",
        "allow_file_uploads": True,
        "allow_voice_notes": True,
        "allow_video_calls": True,
        "allow_new_rooms": True,
        "max_file_mb": int(os.environ.get("LANSHARE_MAX_FILE_MB", "100")),
        "max_total_mem_mb": int(os.environ.get("LANSHARE_MAX_MEM_MB", "256")),
        "max_peers_per_room": 50,
        "room_ttl_minutes": 60,
        "msg_rate_limit_per_min": 60,
        "announcement": "",
        "announcement_level": "info",  # info | warn | err
        "announcement_id": "",
        "default_org_room": os.environ.get("LANSHARE_DEFAULT_ROOM", "").strip().upper()[:12],
        "default_org_name": os.environ.get("LANSHARE_ORG_NAME", "").strip()[:48],
    }


class SuperAdminManager:
    """Thread-safe Super Admin auth, global policy store, ban registry, and audit logger."""

    def __init__(self, state_file: Path | None = None, pg_store: NeonPostgresStore | None = None, use_pg: bool = False) -> None:
        self._lock = threading.RLock()
        self._started_at = time.time()
        self._state_file = state_file or (Path(tempfile.gettempdir()) / "lanshare_superadmin_state.json")
        self._pg: NeonPostgresStore | None = pg_store if pg_store is not None else (get_shared_pg_store() if use_pg else None)
        self._pg_last_sync = 0.0
        env_sec = os.environ.get("LANSHARE_SUPERADMIN_SECRET", "").strip()
        self._has_env_secret = bool(env_sec)
        self._loaded_signing_secret = False
        self._secret = env_sec.encode("utf-8") if env_sec else secrets.token_bytes(32)
        self._username = DEFAULT_ADMIN_USER
        self._password_hash = _hash_password(DEFAULT_ADMIN_PASSWORD)
        self._policies: dict[str, Any] = _default_policies()
        self._bans: dict[str, dict[str, Any]] = {}  # key = "ip:<ip>" or "cid:<client_id>"
        self._muted: dict[str, dict[str, Any]] = {}  # key = client_id
        self._kicked: dict[str, dict[str, Any]] = {}  # key = f"{room}:{client_id}"
        self._revoked_jti: dict[str, float] = {}
        self._login_failures: dict[str, deque[float]] = {}
        self._audit: deque[dict[str, Any]] = deque(maxlen=500)
        self._load_state()
        if not self._has_env_secret and not self._loaded_signing_secret:
            # Persist generated random signing secret only once if none was loaded from DB/disk
            self._persist_state_locked()

    def _apply_raw_state_locked(self, raw: dict[str, Any]) -> None:
        try:
            if isinstance(raw.get("policies"), dict):
                self._policies.update(raw["policies"])
            if isinstance(raw.get("bans"), dict):
                self._bans = raw["bans"]
            if isinstance(raw.get("muted"), dict):
                self._muted = raw["muted"]
            if isinstance(raw.get("audit"), list):
                self._audit = deque(raw["audit"][-500:], maxlen=500)
            if isinstance(raw.get("password_hash"), str) and raw["password_hash"].startswith("pbkdf2_sha256$"):
                if raw.get("baseline_user") == DEFAULT_ADMIN_USER:
                    self._password_hash = raw["password_hash"]
            if not self._has_env_secret and isinstance(raw.get("signing_secret"), str) and raw["signing_secret"]:
                try:
                    self._secret = _b64u_decode(raw["signing_secret"])
                    self._loaded_signing_secret = True
                except Exception:  # noqa: BLE001
                    pass
            if isinstance(raw.get("revoked_jti"), dict):
                now = time.time()
                self._revoked_jti = {
                    str(k): float(v) for k, v in raw["revoked_jti"].items()
                    if float(v or 0) > now
                }
            if isinstance(raw.get("kicked"), dict):
                now = time.time()
                self._kicked = {
                    str(k): dict(v) for k, v in raw["kicked"].items()
                    if isinstance(v, dict) and (now - float(v.get("ts", 0))) <= 600.0
                }
        except Exception:  # noqa: BLE001
            pass

    def _sync_from_pg_locked(self, force: bool = False) -> None:
        """Keep all Vercel serverless instances synced with latest Neon Postgres admin policies/announcements."""
        if self._pg is None or not self._pg.enabled:
            return
        now = time.monotonic()
        if not force and (now - self._pg_last_sync) < 30.0:
            return
        self._pg_last_sync = now
        raw = self._pg.load_admin_state()
        if isinstance(raw, dict):
            self._apply_raw_state_locked(raw)

    def _load_state(self) -> None:
        raw = None
        if self._pg is not None and self._pg.enabled:
            raw = self._pg.load_admin_state()
            self._pg_last_sync = time.monotonic()
        if raw is None and self._state_file.exists():
            try:
                raw = json.loads(self._state_file.read_text(encoding="utf-8"))
            except Exception:  # noqa: BLE001
                raw = None
        if not isinstance(raw, dict):
            return
        self._apply_raw_state_locked(raw)

    def _persist_state_locked(self) -> None:
        now = time.time()
        self._revoked_jti = {k: v for k, v in self._revoked_jti.items() if v > now}
        self._kicked = {k: v for k, v in self._kicked.items() if (now - float(v.get("ts", 0))) <= 600.0}
        payload = {
            "baseline_user": DEFAULT_ADMIN_USER,
            "password_hash": self._password_hash,
            "signing_secret": "" if self._has_env_secret else _b64u_encode(self._secret),
            "policies": self._policies,
            "bans": self._bans,
            "muted": self._muted,
            "revoked_jti": self._revoked_jti,
            "kicked": self._kicked,
            "audit": list(self._audit),
        }
        try:
            self._state_file.parent.mkdir(parents=True, exist_ok=True)
            self._state_file.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        except OSError:
            pass
        if self._pg is not None and self._pg.enabled:
            self._pg.save_admin_state(payload)

    # --- Audit Logging ---

    def log_audit(
        self,
        action: str,
        target: str = "",
        details: str = "",
        actor: str = "",
        actor_ip: str = "",
    ) -> dict[str, Any]:
        with self._lock:
            entry = {
                "id": uuid.uuid4().hex[:10],
                "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                "epoch": time.time(),
                "actor": actor or self._username,
                "actor_ip": actor_ip,
                "action": action,
                "target": target,
                "details": details,
            }
            self._audit.appendleft(entry)
            self._persist_state_locked()
            return entry

    def get_audit(self, limit: int = 100, query: str = "") -> list[dict[str, Any]]:
        q = (query or "").strip().lower()
        with self._lock:
            self._sync_from_pg_locked()
            rows = list(self._audit)
        if q:
            rows = [
                r for r in rows
                if q in r.get("action", "").lower()
                or q in r.get("target", "").lower()
                or q in r.get("details", "").lower()
                or q in r.get("actor", "").lower()
            ]
        return rows[: max(1, min(limit, 500))]

    def clear_audit(self, actor_ip: str = "") -> None:
        with self._lock:
            self._audit.clear()
            self._persist_state_locked()
        self.log_audit("audit.clear", "audit_log", "Cleared audit log history", actor_ip=actor_ip)

    # --- Authentication & Signed Tokens ---

    def _is_rate_limited_locked(self, ip: str) -> bool:
        now = time.time()
        q = self._login_failures.get(ip)
        if not q:
            return False
        while q and now - q[0] > LOGIN_WINDOW_SECONDS:
            q.popleft()
        return len(q) >= LOGIN_MAX_FAILURES

    def _record_failure_locked(self, ip: str) -> None:
        q = self._login_failures.setdefault(ip, deque())
        q.append(time.time())

    def login(self, username: str, password: str, client_ip: str = "") -> tuple[bool, dict[str, Any]]:
        ip = client_ip or "unknown"
        with self._lock:
            if self._is_rate_limited_locked(ip):
                return False, {"error": "Too many failed login attempts. Try again in a few minutes.", "status": 429}
            user_ok = hmac.compare_digest((username or "").strip(), self._username)
            pw_ok = _verify_password(password or "", self._password_hash)
            if not (user_ok and pw_ok):
                self._record_failure_locked(ip)
                self.log_audit("auth.login_failed", username or "(empty)", "Invalid credentials", actor="anonymous", actor_ip=ip)
                return False, {"error": "Invalid Super Admin username or password.", "status": 401}

            self._login_failures.pop(ip, None)
            now = int(time.time())
            jti = uuid.uuid4().hex[:16]
            claims = {
                "sub": self._username,
                "role": "super_admin",
                "iat": now,
                "exp": now + TOKEN_TTL_SECONDS,
                "jti": jti,
            }
            token = self._sign_token(claims)
            self.log_audit("auth.login", self._username, "Super Admin signed in", actor=self._username, actor_ip=ip)
            return True, {
                "ok": True,
                "token": token,
                "username": self._username,
                "role": "super_admin",
                "expires_in": TOKEN_TTL_SECONDS,
            }

    def _sign_token(self, claims: dict[str, Any]) -> str:
        body = _b64u_encode(json.dumps(claims, separators=(",", ":")).encode("utf-8"))
        sig = hmac.new(self._secret, body.encode("ascii"), hashlib.sha256).digest()
        return f"{body}.{_b64u_encode(sig)}"

    def verify_token(self, token: str) -> dict[str, Any] | None:
        if not token or "." not in token:
            return None
        try:
            with self._lock:
                self._sync_from_pg_locked()
                sec = self._secret
            body, sig_b64 = token.strip().split(".", 1)
            expected = hmac.new(sec, body.encode("ascii"), hashlib.sha256).digest()
            actual = _b64u_decode(sig_b64)
            if not hmac.compare_digest(expected, actual):
                return None
            claims = json.loads(_b64u_decode(body).decode("utf-8"))
            if not isinstance(claims, dict):
                return None
            if claims.get("role") != "super_admin":
                return None
            if int(claims.get("exp", 0)) < int(time.time()):
                return None
            jti = str(claims.get("jti") or "")
            with self._lock:
                if jti and jti in self._revoked_jti:
                    return None
            return claims
        except Exception:  # noqa: BLE001
            return None

    def logout(self, token: str, actor_ip: str = "") -> None:
        claims = self.verify_token(token)
        if not claims:
            return
        with self._lock:
            now = time.time()
            # Prune expired revocations
            self._revoked_jti = {k: v for k, v in self._revoked_jti.items() if v > now}
            jti = str(claims.get("jti") or "")
            if jti:
                self._revoked_jti[jti] = float(claims.get("exp", now + 3600))
        self.log_audit("auth.logout", str(claims.get("sub", self._username)), "Super Admin signed out", actor_ip=actor_ip)

    def change_password(self, current_password: str, new_password: str, actor_ip: str = "") -> tuple[bool, str]:
        if len(new_password or "") < 8:
            return False, "New password must be at least 8 characters long."
        with self._lock:
            if not _verify_password(current_password or "", self._password_hash):
                return False, "Current password is incorrect."
            self._password_hash = _hash_password(new_password)
            self._persist_state_locked()
        self.log_audit("auth.password_change", self._username, "Super Admin password updated", actor_ip=actor_ip)
        return True, "Super Admin password updated."

    # --- Global Policies ---

    def get_policies(self) -> dict[str, Any]:
        with self._lock:
            self._sync_from_pg_locked()
            return dict(self._policies)

    def public_policies(self) -> dict[str, Any]:
        p = self.get_policies()
        return {
            "maintenance_mode": bool(p["maintenance_mode"]),
            "maintenance_message": str(p["maintenance_message"]),
            "allow_file_uploads": bool(p["allow_file_uploads"]),
            "allow_voice_notes": bool(p["allow_voice_notes"]),
            "allow_video_calls": bool(p["allow_video_calls"]),
            "allow_new_rooms": bool(p["allow_new_rooms"]),
            "max_file_mb": int(p["max_file_mb"]),
            "max_peers_per_room": int(p["max_peers_per_room"]),
            "announcement": str(p["announcement"]),
            "announcement_level": str(p["announcement_level"]),
            "announcement_id": str(p.get("announcement_id") or ""),
            "default_org_room": str(p.get("default_org_room") or ""),
            "default_org_name": str(p.get("default_org_name") or ""),
        }

    def update_policies(self, patch: dict[str, Any], actor_ip: str = "") -> dict[str, Any]:
        changed: list[str] = []
        with self._lock:
            self._sync_from_pg_locked(force=True)
            bool_keys = (
                "maintenance_mode",
                "allow_file_uploads",
                "allow_voice_notes",
                "allow_video_calls",
                "allow_new_rooms",
            )
            for k in bool_keys:
                if k in patch and patch[k] is not None:
                    val = bool(patch[k])
                    if self._policies.get(k) != val:
                        self._policies[k] = val
                        changed.append(f"{k}={val}")

            int_bounds = {
                "max_file_mb": (1, 500),
                "max_total_mem_mb": (32, 2048),
                "max_peers_per_room": (2, 500),
                "room_ttl_minutes": (5, 1440),
                "msg_rate_limit_per_min": (5, 600),
            }
            for k, (lo, hi) in int_bounds.items():
                if k in patch and patch[k] is not None:
                    try:
                        val = max(lo, min(hi, int(patch[k])))
                        if self._policies.get(k) != val:
                            self._policies[k] = val
                            changed.append(f"{k}={val}")
                    except (TypeError, ValueError):
                        pass

            if "maintenance_message" in patch and patch["maintenance_message"] is not None:
                val = str(patch["maintenance_message"]).strip()[:300]
                if val and self._policies.get("maintenance_message") != val:
                    self._policies["maintenance_message"] = val
                    changed.append("maintenance_message")

            if "announcement" in patch and patch["announcement"] is not None:
                val = str(patch["announcement"]).strip()[:300]
                if self._policies.get("announcement") != val or (val and not self._policies.get("announcement_id")):
                    self._policies["announcement"] = val
                    self._policies["announcement_id"] = uuid.uuid4().hex[:10] if val else ""
                    changed.append("announcement=" + (val[:40] if val else "(cleared)"))
                elif val:
                    # Re-publishing the same announcement still bumps announcement_id so dismissed clients see it again
                    self._policies["announcement_id"] = uuid.uuid4().hex[:10]
                    changed.append("announcement=" + val[:40])

            if "announcement_level" in patch and patch["announcement_level"] in ("info", "warn", "err"):
                val = str(patch["announcement_level"])
                if self._policies.get("announcement_level") != val:
                    self._policies["announcement_level"] = val
                    changed.append(f"announcement_level={val}")

            if "default_org_room" in patch and patch["default_org_room"] is not None:
                raw_org = "".join(ch for ch in str(patch["default_org_room"]).strip().upper() if ch.isalnum() or ch in ("-", "_"))[:12]
                if self._policies.get("default_org_room") != raw_org:
                    self._policies["default_org_room"] = raw_org
                    changed.append("default_org_room=" + (raw_org or "(auto-wifi)"))

            if "default_org_name" in patch and patch["default_org_name"] is not None:
                val = str(patch["default_org_name"]).strip()[:48]
                if self._policies.get("default_org_name") != val:
                    self._policies["default_org_name"] = val
                    changed.append("default_org_name=" + (val or "(default)"))

            self._persist_state_locked()
            out = dict(self._policies)

        if changed:
            self.log_audit("policy.update", "global", ", ".join(changed), actor_ip=actor_ip)
        return out

    # --- Bans, Mutes, Kicks ---

    def _prune_bans_locked(self) -> None:
        now = time.time()
        expired = [k for k, v in self._bans.items() if v.get("expires_at") and now > float(v["expires_at"])]
        for k in expired:
            self._bans.pop(k, None)

    def add_ban(
        self,
        target_type: str,
        target_value: str,
        reason: str = "Violation of room rules",
        duration_minutes: int = 0,
        actor_ip: str = "",
    ) -> dict[str, Any]:
        ttype = "ip" if target_type == "ip" else "cid"
        tval = (target_value or "").strip()
        if not tval:
            raise ValueError("Ban target cannot be empty.")
        key = f"{ttype}:{tval}"
        now = time.time()
        exp = (now + duration_minutes * 60.0) if duration_minutes and duration_minutes > 0 else 0.0
        entry = {
            "key": key,
            "type": ttype,
            "value": tval,
            "reason": (reason or "Banned by Super Admin").strip()[:200],
            "created_at": time.strftime("%Y-%m-%d %H:%M:%S"),
            "expires_at": exp,
            "duration_minutes": int(duration_minutes or 0),
        }
        with self._lock:
            self._bans[key] = entry
            self._persist_state_locked()
        self.log_audit("user.ban", key, entry["reason"], actor_ip=actor_ip)
        return entry

    def remove_ban(self, key: str, actor_ip: str = "") -> bool:
        with self._lock:
            removed = self._bans.pop(key, None)
            if removed:
                self._persist_state_locked()
        if removed:
            self.log_audit("user.unban", key, "Ban lifted", actor_ip=actor_ip)
            return True
        return False

    def list_bans(self) -> list[dict[str, Any]]:
        with self._lock:
            self._sync_from_pg_locked()
            self._prune_bans_locked()
            return list(self._bans.values())

    def check_banned(self, client_id: str = "", ip: str = "") -> dict[str, Any] | None:
        with self._lock:
            self._sync_from_pg_locked()
            self._prune_bans_locked()
            if client_id and f"cid:{client_id}" in self._bans:
                return dict(self._bans[f"cid:{client_id}"])
            if ip and f"ip:{ip}" in self._bans:
                return dict(self._bans[f"ip:{ip}"])
        return None

    def set_muted(self, client_id: str, muted: bool, reason: str = "", actor_ip: str = "") -> bool:
        cid = (client_id or "").strip()
        if not cid:
            return False
        with self._lock:
            if muted:
                self._muted[cid] = {
                    "client_id": cid,
                    "reason": (reason or "Muted by Super Admin").strip()[:200],
                    "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
                }
            else:
                self._muted.pop(cid, None)
            self._persist_state_locked()
        self.log_audit("user.mute" if muted else "user.unmute", cid, reason or ("Muted" if muted else "Unmuted"), actor_ip=actor_ip)
        return True

    def is_muted(self, client_id: str) -> dict[str, Any] | None:
        with self._lock:
            self._sync_from_pg_locked()
            m = self._muted.get(client_id)
            return dict(m) if m else None

    def mark_kicked(self, room_code: str, client_id: str, reason: str = "Removed by Super Admin") -> None:
        key = f"{room_code.upper()}:{client_id}"
        with self._lock:
            self._kicked[key] = {"reason": reason, "ts": time.time()}
            self._persist_state_locked()

    def consume_kicked(self, room_code: str, client_id: str) -> str | None:
        key = f"{room_code.upper()}:{client_id}"
        with self._lock:
            self._sync_from_pg_locked()
            info = self._kicked.pop(key, None)
            if not info:
                return None
            self._persist_state_locked()
            if time.time() - float(info.get("ts", 0)) > 600.0:
                return None
            return str(info.get("reason") or "Removed by Super Admin")

    @property
    def uptime_seconds(self) -> int:
        return int(max(0.0, time.time() - self._started_at))

    @property
    def username(self) -> str:
        return self._username

    def capabilities(self) -> list[dict[str, Any]]:
        return SUPER_ADMIN_CAPABILITIES


_USE_PG_DEFAULT = bool(os.environ.get("VERCEL") or os.environ.get("LANSHARE_CLOUD"))
SUPER_ADMIN = SuperAdminManager(use_pg=_USE_PG_DEFAULT)
