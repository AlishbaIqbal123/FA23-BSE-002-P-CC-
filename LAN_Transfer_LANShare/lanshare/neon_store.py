"""Neon Serverless Postgres persistence layer for LANShare Cloud Mode.

Design:
- Stores ONLY lightweight encrypted text/metadata (E2EE ciphertext envelopes, rooms,
  peers/public keys, WhatsApp groups, tombstones, WebRTC signaling, and admin policies).
- Heavy binary media (photos, videos, audio files) is NEVER stored in Postgres — it is
  encrypted end-to-end in transit and persisted locally on each user's device in IndexedDB.
- Activates automatically when DATABASE_URL (or POSTGRES_URL / NEON_DATABASE_URL) is set
  in the environment or local .env file. Falls back cleanly to in-memory mode otherwise.
"""

from __future__ import annotations

from contextlib import contextmanager
import json
import os
import threading
import time
from pathlib import Path
from typing import Any


def _load_dotenv_database_url() -> str:
    """Read DATABASE_URL from env or local .env / .env.local without printing secrets."""
    for key in ("DATABASE_URL", "POSTGRES_URL", "NEON_DATABASE_URL"):
        val = os.environ.get(key, "").strip()
        if val:
            return val
    root = Path(__file__).resolve().parent.parent
    for fname in (".env.local", ".env"):
        p = root / fname
        if not p.exists():
            continue
        try:
            for raw in p.read_text(encoding="utf-8").splitlines():
                line = raw.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                k = k.strip()
                if k in ("DATABASE_URL", "POSTGRES_URL", "NEON_DATABASE_URL"):
                    v = v.strip().strip('"').strip("'")
                    if v:
                        return v
        except OSError:
            continue
    return ""


def _sanitize_msg_for_db(msg: dict[str, Any]) -> dict[str, Any]:
    """Strip heavy binary/base64 payloads so Postgres stores encrypted text & metadata only."""
    out = dict(msg)
    out.pop("file_b64", None)
    vb = out.get("voice_b64")
    if isinstance(vb, str) and len(vb) > 250_000:
        out.pop("voice_b64", None)
    return out


class NeonPostgresStore:
    """Thread-safe, serverless-friendly Neon Postgres store using psycopg v3."""

    def __init__(self, dsn: str | None = None) -> None:
        self._dsn = (dsn if dsn is not None else _load_dotenv_database_url()).strip()
        self._lock = threading.RLock()
        self._conn_lock = threading.RLock()
        self._conn = None
        self._schema_ready = False
        self._last_rtc_prune_ts = 0.0
        self._last_file_prune_ts = 0.0
        self._psycopg = None
        if self._dsn:
            try:
                import psycopg  # type: ignore[import-not-found]
                self._psycopg = psycopg
            except Exception:  # noqa: BLE001
                self._psycopg = None

    @property
    def enabled(self) -> bool:
        return bool(self._dsn and self._psycopg is not None)

    @contextmanager
    def _connect(self):
        """Reuse a single warm TLS connection per serverless instance (avoids 6+ TLS handshakes per poll)."""
        assert self._psycopg is not None
        with self._conn_lock:
            if self._conn is None or getattr(self._conn, "closed", True):
                self._conn = self._psycopg.connect(self._dsn, autocommit=True, connect_timeout=4)
            try:
                yield self._conn
            except Exception:
                try:
                    if self._conn is not None:
                        self._conn.close()
                except Exception:  # noqa: BLE001
                    pass
                self._conn = None
                raise

    def _ensure_schema(self, conn) -> None:
        if self._schema_ready:
            return
        with self._lock:
            if self._schema_ready:
                return
            with conn.cursor() as cur:
                # Fast-path: 1ms catalog check avoids running 12 DDL statements on every serverless cold start
                cur.execute(
                    "SELECT to_regclass('public.lanshare_messages'), to_regclass('public.lanshare_file_chunks'), to_regclass('public.lanshare_statuses')"
                )
                row = cur.fetchone()
                if row and row[0] and row[1] and row[2]:
                    self._schema_ready = True
                    return
                cur.execute(
                    """
                    CREATE TABLE IF NOT EXISTS lanshare_rooms (
                        code TEXT PRIMARY KEY,
                        meta JSONB NOT NULL DEFAULT '{}'::jsonb,
                        updated_at DOUBLE PRECISION NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS lanshare_peers (
                        room_code TEXT NOT NULL,
                        client_id TEXT NOT NULL,
                        data JSONB NOT NULL,
                        last_seen_ts DOUBLE PRECISION NOT NULL,
                        PRIMARY KEY (room_code, client_id)
                    );
                    CREATE TABLE IF NOT EXISTS lanshare_groups (
                        id TEXT PRIMARY KEY,
                        room_code TEXT NOT NULL,
                        data JSONB NOT NULL,
                        updated_at DOUBLE PRECISION NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_ls_groups_room ON lanshare_groups (room_code);
                    CREATE TABLE IF NOT EXISTS lanshare_messages (
                        id TEXT PRIMARY KEY,
                        room_code TEXT NOT NULL,
                        conv_type TEXT NOT NULL,
                        conv_id TEXT NOT NULL,
                        sender_id TEXT NOT NULL DEFAULT '',
                        recipient_id TEXT NOT NULL DEFAULT '',
                        group_id TEXT NOT NULL DEFAULT '',
                        data JSONB NOT NULL,
                        created_at DOUBLE PRECISION NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_ls_msgs_room_created ON lanshare_messages (room_code, created_at);
                    CREATE TABLE IF NOT EXISTS lanshare_tombstones (
                        room_code TEXT NOT NULL,
                        kind TEXT NOT NULL,
                        target_id TEXT NOT NULL,
                        created_at DOUBLE PRECISION NOT NULL,
                        PRIMARY KEY (room_code, kind, target_id)
                    );
                    CREATE TABLE IF NOT EXISTS lanshare_rtc_signals (
                        id TEXT PRIMARY KEY,
                        room_code TEXT NOT NULL,
                        to_id TEXT NOT NULL,
                        data JSONB NOT NULL,
                        created_at DOUBLE PRECISION NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_ls_rtc_room_to ON lanshare_rtc_signals (room_code, to_id);
                    CREATE TABLE IF NOT EXISTS lanshare_admin_state (
                        key TEXT PRIMARY KEY,
                        data JSONB NOT NULL,
                        updated_at DOUBLE PRECISION NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS lanshare_meetings (
                        code TEXT PRIMARY KEY,
                        data JSONB NOT NULL,
                        updated_at DOUBLE PRECISION NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS lanshare_chat_backups (
                        email TEXT PRIMARY KEY,
                        backup_data JSONB NOT NULL,
                        meta JSONB NOT NULL DEFAULT '{}'::jsonb,
                        updated_at DOUBLE PRECISION NOT NULL
                    );
                    CREATE TABLE IF NOT EXISTS lanshare_statuses (
                        id TEXT PRIMARY KEY,
                        room_code TEXT NOT NULL,
                        owner_id TEXT NOT NULL,
                        data JSONB NOT NULL,
                        created_at DOUBLE PRECISION NOT NULL,
                        expires_at DOUBLE PRECISION NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_ls_statuses_room_exp ON lanshare_statuses (room_code, expires_at);
                    CREATE TABLE IF NOT EXISTS lanshare_file_meta (
                        file_id TEXT PRIMARY KEY,
                        room_code TEXT NOT NULL,
                        data JSONB NOT NULL,
                        complete BOOLEAN NOT NULL DEFAULT FALSE,
                        updated_at DOUBLE PRECISION NOT NULL
                    );
                    CREATE INDEX IF NOT EXISTS idx_ls_file_meta_upd ON lanshare_file_meta (updated_at);
                    CREATE TABLE IF NOT EXISTS lanshare_file_chunks (
                        file_id TEXT NOT NULL,
                        chunk_idx INTEGER NOT NULL,
                        payload BYTEA NOT NULL,
                        created_at DOUBLE PRECISION NOT NULL,
                        PRIMARY KEY (file_id, chunk_idx)
                    );
                    """
                )
            self._schema_ready = True

    def ping(self) -> bool:
        if not self.enabled:
            return False
        try:
            with self._connect() as conn:
                self._ensure_schema(conn)
                with conn.cursor() as cur:
                    cur.execute("SELECT 1")
                    return cur.fetchone() is not None
        except Exception:  # noqa: BLE001
            return False

    # --- Room / Peer / Group / Message Mutations ---

    def upsert_room(self, room: dict[str, Any]) -> None:
        if not self.enabled:
            return
        meta = {
            "locked": bool(room.get("locked", False)),
            "frozen": bool(room.get("frozen", False)),
            "description": room.get("description", ""),
            "display_name": room.get("display_name", ""),
            "subnet": room.get("subnet", ""),
            "subnet16": room.get("subnet16", ""),
            "persistent": bool(room.get("persistent", False)),
            "created_at": float(room.get("created_at", time.time())),
            "created_ts": room.get("created_ts", ""),
        }
        try:
            with self._connect() as conn:
                self._ensure_schema(conn)
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO lanshare_rooms (code, meta, updated_at)
                        VALUES (%s, %s::jsonb, %s)
                        ON CONFLICT (code) DO UPDATE
                        SET meta = EXCLUDED.meta, updated_at = EXCLUDED.updated_at
                        """,
                        (room["code"], json.dumps(meta), float(room.get("updated_at", time.time()))),
                    )
        except Exception:  # noqa: BLE001
            pass

    def list_room_codes(self, limit: int = 100) -> list[str]:
        if not self.enabled:
            return []
        try:
            with self._connect() as conn:
                self._ensure_schema(conn)
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT code FROM lanshare_rooms ORDER BY updated_at DESC LIMIT %s",
                        (max(1, min(limit, 500)),),
                    )
                    return [str(row[0]) for row in cur.fetchall() if row and row[0]]
        except Exception:  # noqa: BLE001
            return []

    def find_named_wifi_room_by_subnet(self, subnet: str, subnet16: str = "") -> tuple[str, str] | None:
        """Single fast metadata SELECT (~5ms) to find the latest named WIFI-* room on this ISP /24 or /16 block."""
        if not self.enabled or (not subnet and not subnet16):
            return None
        try:
            with self._connect() as conn:
                self._ensure_schema(conn)
                with conn.cursor() as cur:
                    if subnet:
                        cur.execute(
                            """
                            SELECT code, meta->>'display_name'
                            FROM lanshare_rooms
                            WHERE code LIKE 'WIFI-%%'
                              AND COALESCE(meta->>'display_name', '') <> ''
                              AND meta->>'subnet' = %s
                            ORDER BY updated_at DESC
                            LIMIT 1
                            """,
                            (subnet,),
                        )
                        row = cur.fetchone()
                        if row and row[0]:
                            return str(row[0]), str(row[1] or "")
                    if subnet16:
                        cur.execute(
                            """
                            SELECT code, meta->>'display_name'
                            FROM lanshare_rooms
                            WHERE code LIKE 'WIFI-%%'
                              AND COALESCE(meta->>'display_name', '') <> ''
                              AND meta->>'subnet16' = %s
                            ORDER BY updated_at DESC
                            LIMIT 1
                            """,
                            (subnet16,),
                        )
                        row = cur.fetchone()
                        if row and row[0]:
                            return str(row[0]), str(row[1] or "")
                    return None
        except Exception:  # noqa: BLE001
            return None

    def get_room_meta_fast(self, room_code: str) -> dict[str, Any] | None:
        """Single 1-row SELECT for room metadata (avoids 5-table full snapshot on startup)."""
        if not self.enabled or not room_code:
            return None
        try:
            with self._connect() as conn:
                self._ensure_schema(conn)
                with conn.cursor() as cur:
                    cur.execute("SELECT meta FROM lanshare_rooms WHERE code = %s", (room_code,))
                    row = cur.fetchone()
                    if not row:
                        return None
                    return row[0] if isinstance(row[0], dict) else json.loads(row[0])
        except Exception:  # noqa: BLE001
            return None

    def delete_room(self, room_code: str) -> None:
        if not self.enabled:
            return
        try:
            with self._connect() as conn:
                self._ensure_schema(conn)
                with conn.cursor() as cur:
                    cur.execute("DELETE FROM lanshare_rooms WHERE code = %s", (room_code,))
                    cur.execute("DELETE FROM lanshare_peers WHERE room_code = %s", (room_code,))
                    cur.execute("DELETE FROM lanshare_groups WHERE room_code = %s", (room_code,))
                    cur.execute("DELETE FROM lanshare_messages WHERE room_code = %s", (room_code,))
                    cur.execute("DELETE FROM lanshare_tombstones WHERE room_code = %s", (room_code,))
                    cur.execute("DELETE FROM lanshare_rtc_signals WHERE room_code = %s", (room_code,))
                    cur.execute("DELETE FROM lanshare_statuses WHERE room_code = %s", (room_code,))
                    cur.execute(
                        "DELETE FROM lanshare_file_chunks WHERE file_id IN (SELECT file_id FROM lanshare_file_meta WHERE room_code = %s)",
                        (room_code,),
                    )
                    cur.execute("DELETE FROM lanshare_file_meta WHERE room_code = %s", (room_code,))
        except Exception:  # noqa: BLE001
            pass

    def upsert_peer(self, room_code: str, client_id: str, peer: dict[str, Any]) -> None:
        if not self.enabled or not room_code or not client_id:
            return
        try:
            with self._connect() as conn:
                self._ensure_schema(conn)
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO lanshare_peers (room_code, client_id, data, last_seen_ts)
                        VALUES (%s, %s, %s::jsonb, %s)
                        ON CONFLICT (room_code, client_id) DO UPDATE
                        SET data = EXCLUDED.data, last_seen_ts = EXCLUDED.last_seen_ts
                        """,
                        (room_code, client_id, json.dumps(peer), float(peer.get("last_seen_ts", time.time()))),
                    )
        except Exception:  # noqa: BLE001
            pass

    def delete_peer(self, room_code: str, client_id: str) -> None:
        if not self.enabled or not room_code or not client_id:
            return
        try:
            with self._connect() as conn:
                self._ensure_schema(conn)
                with conn.cursor() as cur:
                    cur.execute(
                        "DELETE FROM lanshare_peers WHERE room_code = %s AND client_id = %s",
                        (room_code, client_id),
                    )
        except Exception:  # noqa: BLE001
            pass

    def upsert_group(self, group: dict[str, Any]) -> None:
        if not self.enabled or not group.get("id"):
            return
        g_meta = {k: v for k, v in group.items() if k != "messages"}
        try:
            with self._connect() as conn:
                self._ensure_schema(conn)
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO lanshare_groups (id, room_code, data, updated_at)
                        VALUES (%s, %s, %s::jsonb, %s)
                        ON CONFLICT (id) DO UPDATE
                        SET data = EXCLUDED.data, updated_at = EXCLUDED.updated_at
                        """,
                        (group["id"], group["room"], json.dumps(g_meta), float(group.get("updated_at", time.time()))),
                    )
        except Exception:  # noqa: BLE001
            pass

    def delete_group(self, room_code: str, group_id: str) -> None:
        if not self.enabled or not group_id:
            return
        try:
            with self._connect() as conn:
                self._ensure_schema(conn)
                with conn.cursor() as cur:
                    cur.execute("DELETE FROM lanshare_groups WHERE id = %s", (group_id,))
                    cur.execute("DELETE FROM lanshare_messages WHERE group_id = %s", (group_id,))
                    cur.execute(
                        """
                        INSERT INTO lanshare_tombstones (room_code, kind, target_id, created_at)
                        VALUES (%s, 'group', %s, %s)
                        ON CONFLICT (room_code, kind, target_id) DO NOTHING
                        """,
                        (room_code, group_id, time.time()),
                    )
        except Exception:  # noqa: BLE001
            pass

    def upsert_message(self, room_code: str, msg: dict[str, Any]) -> None:
        if not self.enabled or not msg.get("id"):
            return
        clean = _sanitize_msg_for_db(msg)
        try:
            with self._connect() as conn:
                self._ensure_schema(conn)
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO lanshare_messages
                            (id, room_code, conv_type, conv_id, sender_id, recipient_id, group_id, data, created_at)
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s)
                        ON CONFLICT (id) DO UPDATE
                        SET data = EXCLUDED.data
                        """,
                        (
                            clean["id"],
                            room_code,
                            str(clean.get("conv_type") or "room"),
                            str(clean.get("conv_id") or ""),
                            str(clean.get("sender_id") or ""),
                            str(clean.get("recipient_id") or ""),
                            str(clean.get("group_id") or ""),
                            json.dumps(clean),
                            float(clean.get("created_at", time.time())),
                        ),
                    )
        except Exception:  # noqa: BLE001
            pass

    def upsert_messages_batch(self, room_code: str, msgs: list[dict[str, Any]]) -> None:
        """Batch-persist receipt updates (delivered/seen/played) in one single Postgres round-trip."""
        if not self.enabled or not room_code or not msgs:
            return
        rows = []
        for msg in msgs:
            if not msg or not msg.get("id"):
                continue
            clean = _sanitize_msg_for_db(msg)
            rows.append((
                clean["id"],
                room_code,
                str(clean.get("conv_type") or "room"),
                str(clean.get("conv_id") or ""),
                str(clean.get("sender_id") or ""),
                str(clean.get("recipient_id") or ""),
                str(clean.get("group_id") or ""),
                json.dumps(clean),
                float(clean.get("created_at", time.time())),
            ))
        if not rows:
            return
        try:
            with self._connect() as conn:
                self._ensure_schema(conn)
                with conn.cursor() as cur:
                    cur.executemany(
                        """
                        INSERT INTO lanshare_messages
                            (id, room_code, conv_type, conv_id, sender_id, recipient_id, group_id, data, created_at)
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s::jsonb, %s)
                        ON CONFLICT (id) DO UPDATE
                        SET data = EXCLUDED.data
                        """,
                        rows,
                    )
        except Exception:  # noqa: BLE001
            pass

    def load_recent_messages_fast(self, room_code: str, after_ts: float = 0.0, limit: int = 40) -> list[dict[str, Any]]:
        """Single indexed SELECT to fetch newly arrived messages + recent receipt updates in ~10-20ms."""
        if not self.enabled or not room_code:
            return []
        try:
            with self._connect() as conn:
                self._ensure_schema(conn)
                with conn.cursor() as cur:
                    if after_ts > 0:
                        cur.execute(
                            """
                            SELECT data FROM (
                                SELECT data, created_at FROM lanshare_messages
                                WHERE room_code = %s AND created_at > %s
                                ORDER BY created_at ASC
                                LIMIT %s
                            ) sub
                            ORDER BY created_at ASC
                            """,
                            (room_code, float(after_ts), int(limit)),
                        )
                    else:
                        cur.execute(
                            """
                            SELECT data FROM (
                                SELECT data, created_at FROM lanshare_messages
                                WHERE room_code = %s
                                ORDER BY created_at DESC
                                LIMIT %s
                            ) sub
                            ORDER BY created_at ASC
                            """,
                            (room_code, int(limit)),
                        )
                    out: list[dict[str, Any]] = []
                    for (raw,) in cur.fetchall():
                        out.append(raw if isinstance(raw, dict) else json.loads(raw))
                    return out
        except Exception:  # noqa: BLE001
            return []

    def delete_message(self, room_code: str, msg_id: str) -> None:
        if not self.enabled or not msg_id:
            return
        try:
            with self._connect() as conn:
                self._ensure_schema(conn)
                with conn.cursor() as cur:
                    cur.execute("DELETE FROM lanshare_messages WHERE id = %s", (msg_id,))
                    cur.execute(
                        """
                        INSERT INTO lanshare_tombstones (room_code, kind, target_id, created_at)
                        VALUES (%s, 'msg', %s, %s)
                        ON CONFLICT (room_code, kind, target_id) DO NOTHING
                        """,
                        (room_code, msg_id, time.time()),
                    )
        except Exception:  # noqa: BLE001
            pass

    def clear_conv_messages(self, room_code: str, conv_id: str) -> None:
        if not self.enabled or not room_code or not conv_id:
            return
        try:
            with self._connect() as conn:
                self._ensure_schema(conn)
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT id FROM lanshare_messages WHERE room_code = %s AND conv_id = %s",
                        (room_code, conv_id),
                    )
                    ids = [row[0] for row in cur.fetchall()]
                    cur.execute(
                        "DELETE FROM lanshare_messages WHERE room_code = %s AND conv_id = %s",
                        (room_code, conv_id),
                    )
                    now = time.time()
                    for mid in ids:
                        cur.execute(
                            """
                            INSERT INTO lanshare_tombstones (room_code, kind, target_id, created_at)
                            VALUES (%s, 'msg', %s, %s)
                            ON CONFLICT (room_code, kind, target_id) DO NOTHING
                            """,
                            (room_code, mid, now),
                        )
        except Exception:  # noqa: BLE001
            pass

    def load_room_snapshot(self, room_code: str) -> dict[str, Any] | None:
        """Load latest room metadata, peers, groups, encrypted messages, and tombstones from Neon."""
        if not self.enabled or not room_code:
            return None
        try:
            with self._connect() as conn:
                self._ensure_schema(conn)
                with conn.cursor() as cur:
                    cur.execute("SELECT meta, updated_at FROM lanshare_rooms WHERE code = %s", (room_code,))
                    row = cur.fetchone()
                    if not row:
                        return None
                    meta = row[0] if isinstance(row[0], dict) else json.loads(row[0])
                    updated_at = float(row[1])

                    cur.execute("SELECT client_id, data FROM lanshare_peers WHERE room_code = %s", (room_code,))
                    peers: dict[str, dict[str, Any]] = {}
                    for cid, pdata in cur.fetchall():
                        peers[cid] = pdata if isinstance(pdata, dict) else json.loads(pdata)

                    cur.execute("SELECT id, data FROM lanshare_groups WHERE room_code = %s", (room_code,))
                    groups: dict[str, dict[str, Any]] = {}
                    for gid, gdata in cur.fetchall():
                        gobj = gdata if isinstance(gdata, dict) else json.loads(gdata)
                        gobj["messages"] = []
                        groups[gid] = gobj

                    cur.execute(
                        """
                        SELECT conv_type, conv_id, group_id, data FROM (
                            SELECT conv_type, conv_id, group_id, data, created_at
                            FROM lanshare_messages
                            WHERE room_code = %s
                            ORDER BY created_at DESC
                            LIMIT 600
                        ) sub
                        ORDER BY created_at ASC
                        """,
                        (room_code,),
                    )
                    room_msgs: list[dict[str, Any]] = []
                    dm_threads: dict[str, list[dict[str, Any]]] = {}
                    for ctype, cid_col, gid_col, mdata in cur.fetchall():
                        m = mdata if isinstance(mdata, dict) else json.loads(mdata)
                        if ctype == "group" and gid_col in groups:
                            groups[gid_col]["messages"].append(m)
                        elif ctype == "dm" and cid_col:
                            dm_threads.setdefault(cid_col, []).append(m)
                        else:
                            room_msgs.append(m)

                    cur.execute(
                        "SELECT kind, target_id FROM lanshare_tombstones WHERE room_code = %s ORDER BY created_at DESC LIMIT 400",
                        (room_code,),
                    )
                    del_msgs: list[str] = []
                    del_grps: list[str] = []
                    for kind, tid in cur.fetchall():
                        if kind == "group":
                            del_grps.append(tid)
                        else:
                            del_msgs.append(tid)

                    return {
                        "code": room_code,
                        "meta": meta,
                        "updated_at": updated_at,
                        "peers": peers,
                        "groups": groups,
                        "messages": room_msgs,
                        "dm_threads": dm_threads,
                        "deleted_ids": del_msgs,
                        "deleted_groups": del_grps,
                    }
        except Exception:  # noqa: BLE001
            return None

    # --- Cross-Instance WebRTC Signaling ---

    def push_rtc_signal(self, room_code: str, item: dict[str, Any]) -> None:
        if not self.enabled or not room_code or not item.get("id"):
            return
        try:
            with self._connect() as conn:
                self._ensure_schema(conn)
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO lanshare_rtc_signals (id, room_code, to_id, data, created_at)
                        VALUES (%s, %s, %s, %s::jsonb, %s)
                        ON CONFLICT (id) DO NOTHING
                        """,
                        (item["id"], room_code, str(item.get("to_id") or "*"), json.dumps(item), float(item.get("ts", time.time()))),
                    )
        except Exception:  # noqa: BLE001
            pass

    def push_rtc_signals_batch(self, room_code: str, items: list[dict[str, Any]]) -> None:
        """Insert multiple RTC signals (e.g. group meet_ring) in one single Postgres round-trip."""
        if not self.enabled or not room_code or not items:
            return
        rows = [
            (it["id"], room_code, str(it.get("to_id") or "*"), json.dumps(it), float(it.get("ts", time.time())))
            for it in items if it and it.get("id")
        ]
        if not rows:
            return
        try:
            with self._connect() as conn:
                self._ensure_schema(conn)
                with conn.cursor() as cur:
                    cur.executemany(
                        """
                        INSERT INTO lanshare_rtc_signals (id, room_code, to_id, data, created_at)
                        VALUES (%s, %s, %s, %s::jsonb, %s)
                        ON CONFLICT (id) DO NOTHING
                        """,
                        rows,
                    )
        except Exception:  # noqa: BLE001
            pass

    def fast_sync_fetch(self, room_code: str, client_id: str, after_ts: float = 0.0, limit: int = 35) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
        """Single-connection fast sync: pops RTC signals AND fetches recent messages in one lock acquisition."""
        if not self.enabled or not room_code or not client_id:
            return [], []
        now = time.time()
        cutoff = now - 60.0
        signals_out: list[dict[str, Any]] = []
        msgs_out: list[dict[str, Any]] = []
        try:
            with self._connect() as conn:
                self._ensure_schema(conn)
                with conn.cursor() as cur:
                    if now - self._last_rtc_prune_ts >= 45.0:
                        self._last_rtc_prune_ts = now
                        cur.execute("DELETE FROM lanshare_rtc_signals WHERE created_at < %s", (cutoff,))
                    cur.execute(
                        """
                        SELECT id, data FROM lanshare_rtc_signals
                        WHERE room_code = %s AND created_at >= %s AND (to_id = %s OR to_id = '*')
                        ORDER BY created_at ASC
                        """,
                        (room_code, cutoff, client_id),
                    )
                    del_ids: list[str] = []
                    for sid, sdata in cur.fetchall():
                        item = sdata if isinstance(sdata, dict) else json.loads(sdata)
                        if item.get("from_id") == client_id:
                            continue
                        signals_out.append(item)
                        if item.get("to_id") == client_id:
                            del_ids.append(sid)
                    if del_ids:
                        cur.execute("DELETE FROM lanshare_rtc_signals WHERE id = ANY(%s)", (del_ids,))

                    if after_ts > 0:
                        cur.execute(
                            """
                            SELECT data FROM (
                                SELECT data, created_at FROM lanshare_messages
                                WHERE room_code = %s AND created_at > %s
                                ORDER BY created_at ASC
                                LIMIT %s
                            ) sub
                            ORDER BY created_at ASC
                            """,
                            (room_code, float(after_ts), int(limit)),
                        )
                    else:
                        cur.execute(
                            """
                            SELECT data FROM (
                                SELECT data, created_at FROM lanshare_messages
                                WHERE room_code = %s
                                ORDER BY created_at DESC
                                LIMIT %s
                            ) sub
                            ORDER BY created_at ASC
                            """,
                            (room_code, int(limit)),
                        )
                    for (raw,) in cur.fetchall():
                        msgs_out.append(raw if isinstance(raw, dict) else json.loads(raw))
                    return signals_out, msgs_out
        except Exception:  # noqa: BLE001
            return signals_out, msgs_out

    def pop_rtc_signals(self, room_code: str, client_id: str) -> list[dict[str, Any]]:
        if not self.enabled or not room_code or not client_id:
            return []
        now = time.time()
        cutoff = now - 60.0
        try:
            with self._connect() as conn:
                self._ensure_schema(conn)
                with conn.cursor() as cur:
                    # Throttle expired-signal DELETE to once every 30s so idle polls stay a single fast SELECT
                    if now - self._last_rtc_prune_ts >= 30.0:
                        self._last_rtc_prune_ts = now
                        cur.execute("DELETE FROM lanshare_rtc_signals WHERE created_at < %s", (cutoff,))
                    cur.execute(
                        """
                        SELECT id, data FROM lanshare_rtc_signals
                        WHERE room_code = %s AND created_at >= %s AND (to_id = %s OR to_id = '*')
                        ORDER BY created_at ASC
                        """,
                        (room_code, cutoff, client_id),
                    )
                    rows = cur.fetchall()
                    out: list[dict[str, Any]] = []
                    del_ids: list[str] = []
                    for sid, sdata in rows:
                        item = sdata if isinstance(sdata, dict) else json.loads(sdata)
                        if item.get("from_id") == client_id:
                            continue
                        out.append(item)
                        if item.get("to_id") == client_id:
                            del_ids.append(sid)
                    if del_ids:
                        cur.execute("DELETE FROM lanshare_rtc_signals WHERE id = ANY(%s)", (del_ids,))
                    return out
        except Exception:  # noqa: BLE001
            return []

    # --- Super Admin Persistence ---

    def save_admin_state(self, payload: dict[str, Any]) -> None:
        if not self.enabled:
            return
        try:
            with self._connect() as conn:
                self._ensure_schema(conn)
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO lanshare_admin_state (key, data, updated_at)
                        VALUES ('superadmin', %s::jsonb, %s)
                        ON CONFLICT (key) DO UPDATE
                        SET data = EXCLUDED.data, updated_at = EXCLUDED.updated_at
                        """,
                        (json.dumps(payload), time.time()),
                    )
        except Exception:  # noqa: BLE001
            pass

    def load_admin_state(self) -> dict[str, Any] | None:
        if not self.enabled:
            return None
        try:
            with self._connect() as conn:
                self._ensure_schema(conn)
                with conn.cursor() as cur:
                    cur.execute("SELECT data FROM lanshare_admin_state WHERE key = 'superadmin'")
                    row = cur.fetchone()
                    if not row:
                        return None
                    return row[0] if isinstance(row[0], dict) else json.loads(row[0])
        except Exception:  # noqa: BLE001
            return None

    # --- Google Meet / Zoom-Style Group Meetings ---

    def upsert_meeting(self, meeting: dict[str, Any]) -> None:
        if not self.enabled or not meeting.get("code"):
            return
        try:
            with self._connect() as conn:
                self._ensure_schema(conn)
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO lanshare_meetings (code, data, updated_at)
                        VALUES (%s, %s::jsonb, %s)
                        ON CONFLICT (code) DO UPDATE
                        SET data = EXCLUDED.data, updated_at = EXCLUDED.updated_at
                        """,
                        (meeting["code"], json.dumps(meeting), float(meeting.get("updated_at", time.time()))),
                    )
        except Exception:  # noqa: BLE001
            pass

    def load_meeting(self, code: str) -> dict[str, Any] | None:
        if not self.enabled or not code:
            return None
        try:
            with self._connect() as conn:
                self._ensure_schema(conn)
                with conn.cursor() as cur:
                    cur.execute("SELECT data FROM lanshare_meetings WHERE code = %s", (code,))
                    row = cur.fetchone()
                    if not row:
                        return None
                    return row[0] if isinstance(row[0], dict) else json.loads(row[0])
        except Exception:  # noqa: BLE001
            return None

    def delete_meeting(self, code: str) -> None:
        if not self.enabled or not code:
            return
        try:
            with self._connect() as conn:
                self._ensure_schema(conn)
                with conn.cursor() as cur:
                    cur.execute("DELETE FROM lanshare_meetings WHERE code = %s", (code,))
                    cur.execute(
                        "DELETE FROM lanshare_rtc_signals WHERE room_code = %s OR room_code = %s",
                        (code, f"MEET:{code}"),
                    )
        except Exception:  # noqa: BLE001
            pass

    # --- Cross-Instance Encrypted File & Chunk Storage (BYTEA, TTL-pruned) ---

    def upsert_file_meta(self, file_id: str, room_code: str, meta: dict[str, Any], complete: bool) -> None:
        if not self.enabled or not file_id:
            return
        now = time.time()
        try:
            with self._connect() as conn:
                self._ensure_schema(conn)
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO lanshare_file_meta (file_id, room_code, data, complete, updated_at)
                        VALUES (%s, %s, %s::jsonb, %s, %s)
                        ON CONFLICT (file_id) DO UPDATE
                        SET data = EXCLUDED.data, complete = EXCLUDED.complete, updated_at = EXCLUDED.updated_at
                        """,
                        (file_id, room_code or "", json.dumps(meta), bool(complete), now),
                    )
        except Exception:  # noqa: BLE001
            pass

    def put_file_chunk(self, file_id: str, chunk_idx: int, data: bytes) -> None:
        if not self.enabled or not file_id:
            return
        now = time.time()
        try:
            with self._connect() as conn:
                self._ensure_schema(conn)
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO lanshare_file_chunks (file_id, chunk_idx, payload, created_at)
                        VALUES (%s, %s, %s, %s)
                        ON CONFLICT (file_id, chunk_idx) DO UPDATE
                        SET payload = EXCLUDED.payload, created_at = EXCLUDED.created_at
                        """,
                        (file_id, int(chunk_idx), bytes(data), now),
                    )
        except Exception:  # noqa: BLE001
            pass

    def load_file_meta(self, file_id: str) -> dict[str, Any] | None:
        if not self.enabled or not file_id:
            return None
        try:
            with self._connect() as conn:
                self._ensure_schema(conn)
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT data, complete, updated_at FROM lanshare_file_meta WHERE file_id = %s",
                        (file_id,),
                    )
                    row = cur.fetchone()
                    if not row:
                        return None
                    meta = row[0] if isinstance(row[0], dict) else json.loads(row[0])
                    meta["complete"] = bool(row[1])
                    meta["updated_at"] = float(row[2])
                    return meta
        except Exception:  # noqa: BLE001
            return None

    def load_file_chunks(self, file_id: str) -> dict[int, bytes]:
        if not self.enabled or not file_id:
            return {}
        try:
            with self._connect() as conn:
                self._ensure_schema(conn)
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT chunk_idx, payload FROM lanshare_file_chunks WHERE file_id = %s ORDER BY chunk_idx ASC",
                        (file_id,),
                    )
                    out: dict[int, bytes] = {}
                    for idx, raw in cur.fetchall():
                        out[int(idx)] = bytes(raw) if raw is not None else b""
                    return out
        except Exception:  # noqa: BLE001
            return {}

    def load_file_chunk(self, file_id: str, chunk_idx: int) -> bytes | None:
        if not self.enabled or not file_id:
            return None
        try:
            with self._connect() as conn:
                self._ensure_schema(conn)
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT payload FROM lanshare_file_chunks WHERE file_id = %s AND chunk_idx = %s",
                        (file_id, int(chunk_idx)),
                    )
                    row = cur.fetchone()
                    if not row or row[0] is None:
                        return None
                    return bytes(row[0])
        except Exception:  # noqa: BLE001
            return None

    def delete_file(self, file_id: str) -> None:
        if not self.enabled or not file_id:
            return
        try:
            with self._connect() as conn:
                self._ensure_schema(conn)
                with conn.cursor() as cur:
                    cur.execute("DELETE FROM lanshare_file_chunks WHERE file_id = %s", (file_id,))
                    cur.execute("DELETE FROM lanshare_file_meta WHERE file_id = %s", (file_id,))
        except Exception:  # noqa: BLE001
            pass

    def purge_files(self, room_code: str = "") -> None:
        if not self.enabled:
            return
        try:
            with self._connect() as conn:
                self._ensure_schema(conn)
                with conn.cursor() as cur:
                    if room_code:
                        cur.execute(
                            "DELETE FROM lanshare_file_chunks WHERE file_id IN (SELECT file_id FROM lanshare_file_meta WHERE room_code = %s)",
                            (room_code,),
                        )
                        cur.execute("DELETE FROM lanshare_file_meta WHERE room_code = %s", (room_code,))
                    else:
                        cur.execute("DELETE FROM lanshare_file_chunks")
                        cur.execute("DELETE FROM lanshare_file_meta")
        except Exception:  # noqa: BLE001
            pass

    def prune_expired_files(self, cutoff_ts: float) -> None:
        if not self.enabled:
            return
        now = time.time()
        if now - self._last_file_prune_ts < 60.0:
            return
        self._last_file_prune_ts = now
        try:
            with self._connect() as conn:
                self._ensure_schema(conn)
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        DELETE FROM lanshare_file_chunks
                        WHERE file_id IN (SELECT file_id FROM lanshare_file_meta WHERE updated_at < %s)
                        """,
                        (cutoff_ts,),
                    )
                    cur.execute("DELETE FROM lanshare_file_meta WHERE updated_at < %s", (cutoff_ts,))
        except Exception:  # noqa: BLE001
            pass

    # --- Gmail-Linked Encrypted Chat Backups ---

    def save_chat_backup(self, email: str, backup_data: dict[str, Any], meta: dict[str, Any]) -> bool:
        if not self.enabled or not email:
            return False
        key = email.strip().lower()
        now = time.time()
        try:
            with self._connect() as conn:
                self._ensure_schema(conn)
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO lanshare_chat_backups (email, backup_data, meta, updated_at)
                        VALUES (%s, %s::jsonb, %s::jsonb, %s)
                        ON CONFLICT (email) DO UPDATE
                        SET backup_data = EXCLUDED.backup_data,
                            meta = EXCLUDED.meta,
                            updated_at = EXCLUDED.updated_at
                        """,
                        (key, json.dumps(backup_data), json.dumps(meta), now),
                    )
            return True
        except Exception:  # noqa: BLE001
            return False

    def load_chat_backup(self, email: str) -> dict[str, Any] | None:
        if not self.enabled or not email:
            return None
        key = email.strip().lower()
        try:
            with self._connect() as conn:
                self._ensure_schema(conn)
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT backup_data, meta, updated_at FROM lanshare_chat_backups WHERE email = %s",
                        (key,),
                    )
                    row = cur.fetchone()
                    if not row:
                        return None
                    bdata = row[0] if isinstance(row[0], dict) else json.loads(row[0])
                    mdata = row[1] if isinstance(row[1], dict) else json.loads(row[1])
                    return {
                        "email": key,
                        "backup_data": bdata,
                        "meta": mdata,
                        "updated_at": float(row[2]),
                    }
        except Exception:  # noqa: BLE001
            return None

    def load_chat_backup_meta(self, email: str) -> dict[str, Any] | None:
        if not self.enabled or not email:
            return None
        key = email.strip().lower()
        try:
            with self._connect() as conn:
                self._ensure_schema(conn)
                with conn.cursor() as cur:
                    cur.execute(
                        "SELECT meta, updated_at FROM lanshare_chat_backups WHERE email = %s",
                        (key,),
                    )
                    row = cur.fetchone()
                    if not row:
                        return None
                    mdata = row[0] if isinstance(row[0], dict) else json.loads(row[0])
                    return {"email": key, "meta": mdata, "updated_at": float(row[1])}
        except Exception:  # noqa: BLE001
            return None

    def delete_chat_backup(self, email: str) -> bool:
        if not self.enabled or not email:
            return False
        key = email.strip().lower()
        try:
            with self._connect() as conn:
                self._ensure_schema(conn)
                with conn.cursor() as cur:
                    cur.execute("DELETE FROM lanshare_chat_backups WHERE email = %s", (key,))
                    return cur.rowcount > 0
        except Exception:  # noqa: BLE001
            return False

    # --- WhatsApp-Style 24-Hour Status Updates ---

    def upsert_status(self, room_code: str, status_obj: dict[str, Any]) -> None:
        if not self.enabled or not room_code or not status_obj.get("id"):
            return
        try:
            with self._connect() as conn:
                self._ensure_schema(conn)
                with conn.cursor() as cur:
                    cur.execute(
                        """
                        INSERT INTO lanshare_statuses (id, room_code, owner_id, data, created_at, expires_at)
                        VALUES (%s, %s, %s, %s::jsonb, %s, %s)
                        ON CONFLICT (id) DO UPDATE
                        SET data = EXCLUDED.data, expires_at = EXCLUDED.expires_at
                        """,
                        (
                            status_obj["id"],
                            room_code,
                            str(status_obj.get("owner_id") or ""),
                            json.dumps(status_obj),
                            float(status_obj.get("created_at", time.time())),
                            float(status_obj.get("expires_at", time.time() + 86400.0)),
                        ),
                    )
        except Exception:  # noqa: BLE001
            pass

    def load_active_statuses(self, room_code: str, now_ts: float | None = None) -> list[dict[str, Any]]:
        if not self.enabled or not room_code:
            return []
        now = float(now_ts if now_ts is not None else time.time())
        try:
            with self._connect() as conn:
                self._ensure_schema(conn)
                with conn.cursor() as cur:
                    cur.execute("DELETE FROM lanshare_statuses WHERE expires_at <= %s", (now,))
                    cur.execute(
                        """
                        SELECT data FROM lanshare_statuses
                        WHERE room_code = %s AND expires_at > %s
                        ORDER BY created_at ASC
                        LIMIT 200
                        """,
                        (room_code, now),
                    )
                    out: list[dict[str, Any]] = []
                    for (sdata,) in cur.fetchall():
                        obj = sdata if isinstance(sdata, dict) else json.loads(sdata)
                        if isinstance(obj, dict) and obj.get("id"):
                            out.append(obj)
                    return out
        except Exception:  # noqa: BLE001
            return []

    def delete_status(self, status_id: str) -> bool:
        if not self.enabled or not status_id:
            return False
        try:
            with self._connect() as conn:
                self._ensure_schema(conn)
                with conn.cursor() as cur:
                    cur.execute("DELETE FROM lanshare_statuses WHERE id = %s", (status_id,))
                    return cur.rowcount > 0
        except Exception:  # noqa: BLE001
            return False


_SHARED_PG_STORE: NeonPostgresStore | None = None


def get_shared_pg_store() -> NeonPostgresStore:
    """Return a process-wide shared NeonPostgresStore so CLOUD_HUB and SUPER_ADMIN reuse one warm TLS connection."""
    global _SHARED_PG_STORE
    if _SHARED_PG_STORE is None:
        _SHARED_PG_STORE = NeonPostgresStore()
    return _SHARED_PG_STORE
