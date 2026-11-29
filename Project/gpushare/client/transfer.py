"""Client-side dataset scanner, manifest builder, and parallel resumable uploader."""

from __future__ import annotations

import hashlib
import io
import json
import tarfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable

import httpx

from shared.constants import CHUNK_BYTES, PARALLEL_STREAMS
from shared.schemas import Manifest, ManifestEntry, TransferPlan

ALLOWED_EXTS = {".jpg", ".jpeg", ".png", ".bmp", ".webp"}


def _hash_one(root: Path, path: Path) -> ManifestEntry | None:
    if path.suffix.lower() not in ALLOWED_EXTS:
        return None
    rel = path.relative_to(root).as_posix()
    parts = rel.split("/")
    # Ignore leading-underscore folders (_unsorted, etc.)
    if any(p.startswith("_") for p in parts[:-1]):
        return None
    label = parts[0] if len(parts) > 1 else None
    h = hashlib.sha256()
    size = 0
    with path.open("rb") as f:
        while buf := f.read(1024 * 1024):
            h.update(buf)
            size += len(buf)
    return ManifestEntry(path=rel, size=size, sha256=h.hexdigest(), label=label)


def build_manifest(
    root: Path,
    workers: int = 4,
    progress_cb: Callable[[int, int], None] | None = None,
) -> Manifest:
    """Scan an images/ folder in parallel and produce a verified Manifest."""
    files = sorted(p for p in root.rglob("*") if p.is_file())
    total = len(files)
    entries: list[ManifestEntry] = []
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        for idx, res in enumerate(pool.map(lambda p: _hash_one(root, p), files), 1):
            if res is not None:
                entries.append(res)
            if progress_cb and (idx % 100 == 0 or idx == total):
                progress_cb(idx, total)
    return Manifest(name=root.name or "dataset", entries=entries)


def pack_batch_tar(root: Path, paths: list[str]) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tf:
        for rel in paths:
            full = root / rel
            tf.add(full, arcname=rel, recursive=False)
    return buf.getvalue()


def upload_dataset(
    client: httpx.Client,
    root: Path,
    manifest: Manifest,
    token: str,
    streams: int = PARALLEL_STREAMS,
    chunk_bytes: int = CHUNK_BYTES,
    progress_cb: Callable[[int, int], None] | None = None,
) -> dict:
    """Register manifest, upload missing batches in parallel chunks with resume, and finalize."""
    headers = {"Authorization": f"Bearer {token}"}
    r = client.post("/v1/datasets", json=manifest.model_dump(), headers=headers)
    r.raise_for_status()
    plan = TransferPlan.model_validate(r.json())

    if not plan.already_ready:
        total_bytes = sum(b.total_bytes for b in plan.batches)
        acked = 0
        for batch in plan.batches:
            if batch.committed:
                acked += batch.total_bytes
                continue
            tar_bytes = pack_batch_tar(root, batch.paths)
            chunks = [tar_bytes[i:i + chunk_bytes] for i in range(0, len(tar_bytes), chunk_bytes)] or [b""]
            done_set = set(batch.uploaded_chunks)

            def _send_chunk(idx: int) -> int:
                if idx in done_set:
                    return 0
                payload = chunks[idx]
                digest = hashlib.sha256(payload).hexdigest()
                resp = client.put(
                    f"/v1/datasets/{plan.dataset_id}/batches/{batch.batch_index}/chunks/{idx}",
                    content=payload,
                    headers={**headers, "X-Chunk-SHA256": digest},
                )
                resp.raise_for_status()
                return len(payload)

            with ThreadPoolExecutor(max_workers=max(1, streams)) as pool:
                for sent in pool.map(_send_chunk, range(len(chunks))):
                    acked += sent
                    if progress_cb:
                        progress_cb(min(acked, total_bytes), max(1, total_bytes))

            c_resp = client.post(
                f"/v1/datasets/{plan.dataset_id}/batches/{batch.batch_index}/commit",
                params={"total_chunks": len(chunks)},
                headers=headers,
            )
            c_resp.raise_for_status()

    fin = client.post(f"/v1/datasets/{plan.dataset_id}/finalize", headers=headers)
    fin.raise_for_status()
    return fin.json()
