"""Content-addressed dataset storage and resumable chunked batch staging."""

from __future__ import annotations

import hashlib
import io
import re
import shutil
import tarfile
from pathlib import Path

from shared.constants import CHUNK_BYTES
from shared.schemas import BatchPlan, Manifest, ManifestEntry, TransferPlan

_SAFE_ID = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")

MAX_BATCH_FILES = 512
MAX_BATCH_BYTES = 256 * 1024 * 1024
MAX_IMAGE_BYTES = 50 * 1024 * 1024
ALLOWED_EXTS = {".jpg", ".jpeg", ".png", ".bmp", ".webp"}


def safe_id(value: str) -> str:
    if not _SAFE_ID.match(value):
        raise ValueError(f"invalid identifier: {value!r}")
    return value


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while chunk := f.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest()


def dataset_id_for_manifest(manifest: Manifest) -> str:
    canonical = "\n".join(f"{e.path}:{e.sha256}:{e.size}" for e in sorted(manifest.entries, key=lambda x: x.path))
    return "ds-" + hashlib.sha256(canonical.encode()).hexdigest()[:12]


class DatasetStore:
    """Manages content-addressed objects, batch chunks, prepared copies, and thumbnails."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.datasets_root = root / "datasets"
        self.jobs_root = root / "jobs"
        self.datasets_root.mkdir(parents=True, exist_ok=True)
        self.jobs_root.mkdir(parents=True, exist_ok=True)

    def ds_dir(self, dataset_id: str) -> Path:
        return self.datasets_root / safe_id(dataset_id)

    def object_path(self, dataset_id: str, sha256_hex: str) -> Path:
        return self.ds_dir(dataset_id) / "objects" / sha256_hex[:2] / sha256_hex[2:4] / f"{sha256_hex}.bin"

    def prepared_path(self, dataset_id: str, rel_path: str) -> Path:
        safe_rel = Path(*[p for p in rel_path.replace("\\", "/").split("/") if p and p != ".."])
        return self.ds_dir(dataset_id) / "prepared" / safe_rel.with_suffix(".jpg")

    def thumb_path(self, dataset_id: str, rel_path: str) -> Path:
        safe_rel = Path(*[p for p in rel_path.replace("\\", "/").split("/") if p and p != ".."])
        return self.ds_dir(dataset_id) / "thumbs" / safe_rel.with_suffix(".jpg")

    def chunk_path(self, dataset_id: str, batch_index: int, chunk_index: int) -> Path:
        return self.ds_dir(dataset_id) / "staging" / f"batch_{batch_index:05d}" / f"chunk_{chunk_index:06d}.part"

    def job_dir(self, job_id: str) -> Path:
        return self.jobs_root / safe_id(job_id)

    def delete_dataset_files(self, dataset_id: str) -> None:
        d = self.ds_dir(dataset_id)
        if d.exists():
            shutil.rmtree(d, ignore_errors=True)

    def build_transfer_plan(self, dataset_id: str, manifest: Manifest) -> tuple[TransferPlan, list[ManifestEntry]]:
        """Filter manifest entries and group accepted ones into <=512 file / <=256 MB batches."""
        accepted: list[ManifestEntry] = []
        rejected: list[dict[str, str]] = []
        for e in manifest.entries:
            ext = Path(e.path).suffix.lower()
            if ext not in ALLOWED_EXTS:
                rejected.append({"path": e.path, "reason": f"UNSUPPORTED_EXT:{ext or 'none'}"})
            elif e.size <= 0:
                rejected.append({"path": e.path, "reason": "EMPTY_FILE"})
            elif e.size > MAX_IMAGE_BYTES:
                rejected.append({"path": e.path, "reason": "FILE_TOO_LARGE"})
            else:
                accepted.append(e)

        batches: list[BatchPlan] = []
        cur_paths: list[str] = []
        cur_bytes = 0
        for e in accepted:
            obj = self.object_path(dataset_id, e.sha256)
            if obj.exists() and obj.stat().st_size == e.size:
                continue  # already deduplicated on server
            if cur_paths and (len(cur_paths) >= MAX_BATCH_FILES or cur_bytes + e.size > MAX_BATCH_BYTES):
                batches.append(BatchPlan(batch_index=len(batches), paths=cur_paths, total_bytes=cur_bytes))
                cur_paths, cur_bytes = [], 0
            cur_paths.append(e.path)
            cur_bytes += e.size
        if cur_paths:
            batches.append(BatchPlan(batch_index=len(batches), paths=cur_paths, total_bytes=cur_bytes))

        plan = TransferPlan(
            dataset_id=dataset_id,
            already_ready=(len(batches) == 0 and len(accepted) > 0),
            accepted_count=len(accepted),
            rejected=rejected,
            batches=batches,
        )
        return plan, accepted

    def write_chunk(
        self, dataset_id: str, batch_index: int, chunk_index: int,
        data: bytes, expected_sha256: str | None = None,
    ) -> None:
        if len(data) > CHUNK_BYTES + 1024:
            raise ValueError("CHUNK_TOO_LARGE")
        if expected_sha256 and sha256_bytes(data) != expected_sha256:
            raise ValueError("CHUNK_HASH_MISMATCH")
        p = self.chunk_path(dataset_id, batch_index, chunk_index)
        p.parent.mkdir(parents=True, exist_ok=True)
        tmp = p.with_suffix(".tmp")
        tmp.write_bytes(data)
        tmp.replace(p)

    def commit_batch(
        self, dataset_id: str, batch_index: int, total_chunks: int,
        expected_entries: dict[str, ManifestEntry],
    ) -> list[str]:
        """Reassemble tar chunks, verify every member's SHA-256, and store content-addressed."""
        stage_dir = self.ds_dir(dataset_id) / "staging" / f"batch_{batch_index:05d}"
        chunks = [self.chunk_path(dataset_id, batch_index, i) for i in range(total_chunks)]
        missing = [i for i, c in enumerate(chunks) if not c.exists()]
        if missing:
            raise FileNotFoundError(f"missing chunks: {missing[:10]}")

        buf = io.BytesIO()
        for c in chunks:
            buf.write(c.read_bytes())
        buf.seek(0)

        committed_paths: list[str] = []
        with tarfile.open(fileobj=buf, mode="r:*") as tf:
            for member in tf.getmembers():
                if not member.isfile():
                    continue
                rel = member.name.lstrip("./").replace("\\", "/")
                entry = expected_entries.get(rel)
                if not entry:
                    continue
                f = tf.extractfile(member)
                if f is None:
                    continue
                raw = f.read()
                if len(raw) != entry.size or sha256_bytes(raw) != entry.sha256:
                    raise ValueError(f"FILE_HASH_MISMATCH:{rel}")
                dst = self.object_path(dataset_id, entry.sha256)
                dst.parent.mkdir(parents=True, exist_ok=True)
                if not dst.exists():
                    tmp = dst.with_suffix(".tmp")
                    tmp.write_bytes(raw)
                    tmp.replace(dst)
                committed_paths.append(rel)

        shutil.rmtree(stage_dir, ignore_errors=True)
        return committed_paths
