"""Parallel image decoding, dHash calculation, 256px caching, and stratified splitting.

Uses OpenCV (cv2) when installed and falls back cleanly to Pillow + NumPy.
"""

from __future__ import annotations

import random
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageOps

try:
    import cv2  # type: ignore
except ImportError:
    cv2 = None

from .db import Database
from .storage import DatasetStore

MAX_PIXELS = 100_000_000


def compute_dhash_array(gray_9x8: np.ndarray) -> str:
    """64-bit difference hash from a 9x8 (W=9, H=8) uint8 grayscale array."""
    diff = gray_9x8[:, 1:] > gray_9x8[:, :-1]
    bits = 0
    for b in diff.flatten():
        bits = (bits << 1) | int(bool(b))
    return f"{bits:016x}"


def dhash_hamming(a: str, b: str) -> int:
    if not a or not b:
        return 64
    return (int(a, 16) ^ int(b, 16)).bit_count()


def prepare_one_image(
    src: Path, prep_dst: Path, thumb_dst: Path, prep_size: int = 256, thumb_size: int = 128,
) -> tuple[bool, int, int, str, str]:
    """Decode, validate, compute dHash, and write cached prepared + thumb JPEGs.

    Returns (valid, width, height, dhash_hex, reject_reason).
    """
    try:
        with Image.open(src) as im:
            im = ImageOps.exif_transpose(im)
            w, h = im.size
            if w <= 0 or h <= 0 or (w * h) > MAX_PIXELS:
                return False, w, h, "", "INVALID_DIMENSIONS"
            rgb = im.convert("RGB")
            gray = rgb.convert("L").resize((9, 8), Image.Resampling.BILINEAR)
            dhash = compute_dhash_array(np.asarray(gray, dtype=np.uint8))

            prep_dst.parent.mkdir(parents=True, exist_ok=True)
            thumb_dst.parent.mkdir(parents=True, exist_ok=True)

            if cv2 is not None:
                bgr = cv2.cvtColor(np.asarray(rgb), cv2.COLOR_RGB2BGR)
                prep_img = cv2.resize(bgr, (prep_size, prep_size), interpolation=cv2.INTER_AREA)
                thumb_img = cv2.resize(bgr, (thumb_size, thumb_size), interpolation=cv2.INTER_AREA)
                cv2.imwrite(str(prep_dst), prep_img, [cv2.IMWRITE_JPEG_QUALITY, 92])
                cv2.imwrite(str(thumb_dst), thumb_img, [cv2.IMWRITE_JPEG_QUALITY, 85])
            else:
                rgb.resize((prep_size, prep_size), Image.Resampling.BILINEAR).save(prep_dst, "JPEG", quality=92)
                rgb.resize((thumb_size, thumb_size), Image.Resampling.BILINEAR).save(thumb_dst, "JPEG", quality=85)
        return True, w, h, dhash, ""
    except Exception as exc:  # noqa: BLE001
        return False, 0, 0, "", f"CORRUPT_IMAGE:{type(exc).__name__}"


def compute_dhash_from_bytes(raw: bytes) -> tuple[str, int, int]:
    """Decode raw bytes (used for query images) into (dhash, width, height)."""
    import io
    with Image.open(io.BytesIO(raw)) as im:
        im = ImageOps.exif_transpose(im)
        w, h = im.size
        gray = im.convert("L").resize((9, 8), Image.Resampling.BILINEAR)
        return compute_dhash_array(np.asarray(gray, dtype=np.uint8)), w, h


def assign_splits(
    entries: list[dict[str, Any]], train_ratio: float = 0.8, val_ratio: float = 0.1, seed: int = 1337,
) -> dict[str, str]:
    """Stratified split by label; tiny classes (<3 items) stay in train so training never sees an empty class."""
    rng = random.Random(seed)
    by_label: dict[str, list[str]] = {}
    for e in entries:
        by_label.setdefault(e.get("label") or "_unlabeled", []).append(e["rel_path"])

    splits: dict[str, str] = {}
    for _, paths in by_label.items():
        rng.shuffle(paths)
        n = len(paths)
        if n < 3:
            for p in paths:
                splits[p] = "train"
            continue
        n_train = max(1, int(round(n * train_ratio)))
        n_val = max(1, int(round(n * val_ratio)))
        if n_train + n_val >= n:
            n_val = 1
            n_train = max(1, n - 2)
        for p in paths[:n_train]:
            splits[p] = "train"
        for p in paths[n_train:n_train + n_val]:
            splits[p] = "val"
        for p in paths[n_train + n_val:]:
            splits[p] = "test"
    return splits


def prepare_dataset(
    db: Database, store: DatasetStore, dataset_id: str, workers: int = 4,
) -> dict[str, Any]:
    """Decode and cache all uploaded images for a dataset in parallel."""
    rows = db.list_images(dataset_id, valid_only=False)

    def _work(row: dict[str, Any]):
        src = store.object_path(dataset_id, row["sha256"])
        if not src.exists():
            return row, False, 0, 0, "", "MISSING_OBJECT"
        ok, w, h, dhash, err = prepare_one_image(
            src,
            store.prepared_path(dataset_id, row["rel_path"]),
            store.thumb_path(dataset_id, row["rel_path"]),
        )
        return row, ok, w, h, dhash, err

    valid_rows: list[dict[str, Any]] = []
    rejected: list[dict[str, str]] = []
    results = []
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        for res in pool.map(_work, rows):
            results.append(res)
            row, ok, _, _, _, err = res
            if ok:
                valid_rows.append(row)
            else:
                rejected.append({"path": row["rel_path"], "reason": err})

    splits = assign_splits(valid_rows)
    class_counts: dict[str, int] = {}
    for row, ok, w, h, dhash, err in results:
        sp = splits.get(row["rel_path"], "train") if ok else ""
        db.update_image_prep(dataset_id, row["rel_path"], dhash, w, h, sp, ok, err)
        if ok and row.get("label"):
            class_counts[row["label"]] = class_counts.get(row["label"], 0) + 1

    state = "READY" if valid_rows else "EMPTY_DATASET"
    db.set_dataset_state(dataset_id, state, valid_count=len(valid_rows),
                         reject_count=len(rejected), classes=class_counts)
    return {
        "dataset_id": dataset_id,
        "state": state,
        "valid_count": len(valid_rows),
        "reject_count": len(rejected),
        "classes": class_counts,
        "rejected": rejected[:50],
    }
