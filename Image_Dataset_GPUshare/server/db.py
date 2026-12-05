"""SQLite metadata store for datasets, images, chunked uploads, jobs, epochs, and experiments."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator


SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;

CREATE TABLE IF NOT EXISTS tokens (
    token TEXT PRIMARY KEY,
    client_id TEXT NOT NULL,
    expires_at REAL NOT NULL,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS datasets (
    dataset_id TEXT PRIMARY KEY,
    root_label TEXT NOT NULL,
    manifest_sha256 TEXT NOT NULL,
    image_count INTEGER NOT NULL,
    valid_count INTEGER DEFAULT 0,
    reject_count INTEGER DEFAULT 0,
    label_mode TEXT NOT NULL,
    classes_json TEXT NOT NULL,
    state TEXT NOT NULL,
    created_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS images (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    dataset_id TEXT NOT NULL REFERENCES datasets(dataset_id) ON DELETE CASCADE,
    rel_path TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    size INTEGER NOT NULL,
    dhash TEXT DEFAULT '',
    width INTEGER DEFAULT 0,
    height INTEGER DEFAULT 0,
    label TEXT DEFAULT '',
    split TEXT DEFAULT 'train',
    valid INTEGER DEFAULT 1,
    reject_reason TEXT DEFAULT '',
    UNIQUE(dataset_id, rel_path)
);

CREATE TABLE IF NOT EXISTS upload_batches (
    dataset_id TEXT NOT NULL REFERENCES datasets(dataset_id) ON DELETE CASCADE,
    batch_index INTEGER NOT NULL,
    paths_json TEXT NOT NULL,
    total_bytes INTEGER NOT NULL,
    chunks_json TEXT NOT NULL DEFAULT '[]',
    committed INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY(dataset_id, batch_index)
);

CREATE TABLE IF NOT EXISTS jobs (
    job_id TEXT PRIMARY KEY,
    dataset_id TEXT NOT NULL REFERENCES datasets(dataset_id) ON DELETE CASCADE,
    job_name TEXT NOT NULL,
    config_json TEXT NOT NULL,
    state TEXT NOT NULL,
    priority INTEGER NOT NULL DEFAULT 0,
    submitted_by TEXT NOT NULL,
    resolved_batch_size INTEGER DEFAULT 0,
    grad_accum_steps INTEGER DEFAULT 1,
    queued_at REAL NOT NULL,
    started_at REAL,
    finished_at REAL,
    error TEXT DEFAULT ''
);

CREATE TABLE IF NOT EXISTS epochs (
    job_id TEXT NOT NULL REFERENCES jobs(job_id) ON DELETE CASCADE,
    epoch INTEGER NOT NULL,
    train_loss REAL NOT NULL,
    val_loss REAL NOT NULL,
    val_acc REAL NOT NULL,
    lr REAL NOT NULL,
    secs REAL NOT NULL,
    throughput REAL NOT NULL,
    PRIMARY KEY(job_id, epoch)
);

CREATE TABLE IF NOT EXISTS artifacts (
    job_id TEXT NOT NULL REFERENCES jobs(job_id) ON DELETE CASCADE,
    kind TEXT NOT NULL,
    path TEXT NOT NULL,
    bytes INTEGER NOT NULL,
    sha256 TEXT NOT NULL,
    PRIMARY KEY(job_id, kind)
);

CREATE TABLE IF NOT EXISTS experiments (
    experiment_id TEXT PRIMARY KEY,
    job_id TEXT,
    device TEXT NOT NULL,
    device_name TEXT NOT NULL,
    throughput REAL NOT NULL,
    wall_clock REAL NOT NULL,
    peak_mem_mb REAL NOT NULL,
    accuracy REAL NOT NULL,
    config_json TEXT NOT NULL,
    created_at REAL NOT NULL
);
"""


class Database:
    """Thread-safe SQLite wrapper using WAL mode."""

    def __init__(self, db_path: Path) -> None:
        self.path = db_path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.path), timeout=30.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with self.tx() as conn:
            conn.executescript(SCHEMA)

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            conn = self._connect()
            try:
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    # -- tokens ------------------------------------------------------------
    def save_token(self, token: str, client_id: str, ttl_secs: float = 43200.0) -> float:
        now = time.time()
        exp = now + ttl_secs
        with self.tx() as c:
            c.execute(
                "INSERT OR REPLACE INTO tokens(token, client_id, expires_at, created_at) VALUES(?,?,?,?)",
                (token, client_id, exp, now),
            )
        return exp

    def get_token_client(self, token: str) -> str | None:
        now = time.time()
        with self.tx() as c:
            row = c.execute(
                "SELECT client_id, expires_at FROM tokens WHERE token=?", (token,)
            ).fetchone()
            if not row or row["expires_at"] < now:
                return None
            return str(row["client_id"])

    # -- datasets ----------------------------------------------------------
    def get_dataset(self, dataset_id: str) -> dict[str, Any] | None:
        with self.tx() as c:
            row = c.execute("SELECT * FROM datasets WHERE dataset_id=?", (dataset_id,)).fetchone()
            return dict(row) if row else None

    def upsert_dataset(
        self, dataset_id: str, root_label: str, manifest_sha256: str,
        image_count: int, label_mode: str, classes: dict[str, int], state: str,
    ) -> None:
        with self.tx() as c:
            c.execute(
                """INSERT OR REPLACE INTO datasets
                   (dataset_id, root_label, manifest_sha256, image_count, label_mode, classes_json, state, created_at)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (dataset_id, root_label, manifest_sha256, image_count, label_mode,
                 json.dumps(classes), state, time.time()),
            )

    def set_dataset_state(
        self, dataset_id: str, state: str, valid_count: int | None = None,
        reject_count: int | None = None, classes: dict[str, int] | None = None,
    ) -> None:
        with self.tx() as c:
            if valid_count is not None and reject_count is not None:
                c.execute(
                    "UPDATE datasets SET state=?, valid_count=?, reject_count=?, classes_json=COALESCE(?, classes_json) WHERE dataset_id=?",
                    (state, valid_count, reject_count, json.dumps(classes) if classes is not None else None, dataset_id),
                )
            else:
                c.execute("UPDATE datasets SET state=? WHERE dataset_id=?", (state, dataset_id))

    def delete_dataset(self, dataset_id: str) -> None:
        with self.tx() as c:
            c.execute("DELETE FROM datasets WHERE dataset_id=?", (dataset_id,))

    def insert_images(self, dataset_id: str, entries: list[dict[str, Any]]) -> None:
        with self.tx() as c:
            c.executemany(
                """INSERT OR IGNORE INTO images(dataset_id, rel_path, sha256, size, label)
                   VALUES (?,?,?,?,?)""",
                [(dataset_id, e["path"], e["sha256"], e["size"], e.get("label") or "") for e in entries],
            )

    def update_image_prep(
        self, dataset_id: str, rel_path: str, dhash: str, width: int, height: int,
        split: str, valid: bool, reject_reason: str = "",
    ) -> None:
        with self.tx() as c:
            c.execute(
                """UPDATE images SET dhash=?, width=?, height=?, split=?, valid=?, reject_reason=?
                   WHERE dataset_id=? AND rel_path=?""",
                (dhash, width, height, split, 1 if valid else 0, reject_reason, dataset_id, rel_path),
            )

    def list_images(self, dataset_id: str, valid_only: bool = True) -> list[dict[str, Any]]:
        q = "SELECT * FROM images WHERE dataset_id=?" + (" AND valid=1" if valid_only else "") + " ORDER BY id"
        with self.tx() as c:
            return [dict(r) for r in c.execute(q, (dataset_id,)).fetchall()]

    # -- upload batches ----------------------------------------------------
    def save_upload_batches(self, dataset_id: str, batches: list[dict[str, Any]]) -> None:
        with self.tx() as c:
            c.execute("DELETE FROM upload_batches WHERE dataset_id=?", (dataset_id,))
            c.executemany(
                "INSERT INTO upload_batches(dataset_id, batch_index, paths_json, total_bytes, chunks_json, committed) VALUES (?,?,?,?,?,?)",
                [(dataset_id, b["batch_index"], json.dumps(b["paths"]), b["total_bytes"],
                  b.get("chunks_json", "[]"), 1 if b.get("committed") else 0) for b in batches],
            )

    def get_upload_batches(self, dataset_id: str) -> list[dict[str, Any]]:
        with self.tx() as c:
            rows = c.execute(
                "SELECT * FROM upload_batches WHERE dataset_id=? ORDER BY batch_index", (dataset_id,)
            ).fetchall()
            out = []
            for r in rows:
                d = dict(r)
                d["paths"] = json.loads(d.pop("paths_json"))
                d["uploaded_chunks"] = json.loads(d.pop("chunks_json"))
                d["committed"] = bool(d["committed"])
                out.append(d)
            return out

    def record_chunk(self, dataset_id: str, batch_index: int, chunk_index: int) -> list[int]:
        with self.tx() as c:
            row = c.execute(
                "SELECT chunks_json FROM upload_batches WHERE dataset_id=? AND batch_index=?",
                (dataset_id, batch_index),
            ).fetchone()
            if not row:
                return []
            chunks = set(json.loads(row["chunks_json"]))
            chunks.add(chunk_index)
            ordered = sorted(chunks)
            c.execute(
                "UPDATE upload_batches SET chunks_json=? WHERE dataset_id=? AND batch_index=?",
                (json.dumps(ordered), dataset_id, batch_index),
            )
            return ordered

    def mark_batch_committed(self, dataset_id: str, batch_index: int) -> None:
        with self.tx() as c:
            c.execute(
                "UPDATE upload_batches SET committed=1 WHERE dataset_id=? AND batch_index=?",
                (dataset_id, batch_index),
            )

    # -- jobs --------------------------------------------------------------
    def create_job(
        self, job_id: str, dataset_id: str, job_name: str, config_json: str,
        state: str, submitted_by: str, resolved_batch_size: int, grad_accum_steps: int,
        priority: int = 0,
    ) -> None:
        with self.tx() as c:
            c.execute(
                """INSERT INTO jobs
                   (job_id, dataset_id, job_name, config_json, state, priority, submitted_by,
                    resolved_batch_size, grad_accum_steps, queued_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (job_id, dataset_id, job_name, config_json, state, priority, submitted_by,
                 resolved_batch_size, grad_accum_steps, time.time()),
            )

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self.tx() as c:
            row = c.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
            return dict(row) if row else None

    def list_jobs(self) -> list[dict[str, Any]]:
        with self.tx() as c:
            rows = c.execute(
                "SELECT * FROM jobs ORDER BY priority DESC, queued_at ASC"
            ).fetchall()
            return [dict(r) for r in rows]

    def update_job_state(self, job_id: str, state: str, error: str = "") -> None:
        now = time.time()
        with self.tx() as c:
            if state == "training":
                c.execute(
                    "UPDATE jobs SET state=?, started_at=COALESCE(started_at, ?), error=? WHERE job_id=?",
                    (state, now, error, job_id),
                )
            elif state in ("completed", "failed", "cancelled"):
                c.execute(
                    "UPDATE jobs SET state=?, finished_at=?, error=? WHERE job_id=?",
                    (state, now, error, job_id),
                )
            else:
                c.execute("UPDATE jobs SET state=?, error=? WHERE job_id=?", (state, error, job_id))

    def record_epoch(
        self, job_id: str, epoch: int, train_loss: float, val_loss: float,
        val_acc: float, lr: float, secs: float, throughput: float,
    ) -> None:
        with self.tx() as c:
            c.execute(
                """INSERT OR REPLACE INTO epochs
                   (job_id, epoch, train_loss, val_loss, val_acc, lr, secs, throughput)
                   VALUES (?,?,?,?,?,?,?,?)""",
                (job_id, epoch, train_loss, val_loss, val_acc, lr, secs, throughput),
            )

    def get_epochs(self, job_id: str) -> list[dict[str, Any]]:
        with self.tx() as c:
            rows = c.execute("SELECT * FROM epochs WHERE job_id=? ORDER BY epoch", (job_id,)).fetchall()
            return [dict(r) for r in rows]

    def save_artifact(self, job_id: str, kind: str, path: str, nbytes: int, sha256: str) -> None:
        with self.tx() as c:
            c.execute(
                "INSERT OR REPLACE INTO artifacts(job_id, kind, path, bytes, sha256) VALUES (?,?,?,?,?)",
                (job_id, kind, path, nbytes, sha256),
            )

    def get_artifacts(self, job_id: str) -> list[dict[str, Any]]:
        with self.tx() as c:
            rows = c.execute("SELECT * FROM artifacts WHERE job_id=?", (job_id,)).fetchall()
            return [dict(r) for r in rows]

    def save_experiment(
        self, experiment_id: str, job_id: str | None, device: str, device_name: str,
        throughput: float, wall_clock: float, peak_mem_mb: float, accuracy: float, config_json: str,
    ) -> None:
        with self.tx() as c:
            c.execute(
                """INSERT OR REPLACE INTO experiments
                   (experiment_id, job_id, device, device_name, throughput, wall_clock,
                    peak_mem_mb, accuracy, config_json, created_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                (experiment_id, job_id, device, device_name, throughput, wall_clock,
                 peak_mem_mb, accuracy, config_json, time.time()),
            )

    def list_experiments(self) -> list[dict[str, Any]]:
        with self.tx() as c:
            return [dict(r) for r in c.execute("SELECT * FROM experiments ORDER BY created_at DESC").fetchall()]
