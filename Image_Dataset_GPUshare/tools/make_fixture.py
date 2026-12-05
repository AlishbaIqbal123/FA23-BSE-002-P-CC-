"""Synthetic dataset generator for tests (labeled, unlabeled, duplicates, corrupt files).

    python tools/make_fixture.py out_dir --images 500 --classes 5 --duplicates 10 --corrupt 3
"""

from __future__ import annotations

import argparse
import random
import shutil
from pathlib import Path

import numpy as np
from PIL import Image


def make(out: Path, images: int, classes: int, duplicates: int, corrupt: int,
         unlabeled: bool = False, size: int = 64, seed: int = 0) -> int:
    rng = random.Random(seed)
    np_rng = np.random.default_rng(seed)
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True)
    names = [f"class_{i:02d}" for i in range(classes)]
    # one base colour per class so classes are genuinely separable
    bases = [np_rng.integers(40, 215, 3) for _ in names]
    made: list[Path] = []
    for i in range(images):
        ci = i % classes
        folder = out if unlabeled else out / names[ci]
        folder.mkdir(exist_ok=True)
        noise = np_rng.integers(-35, 35, (size, size, 3))
        arr = np.clip(bases[ci] + noise, 0, 255).astype("uint8")
        p = folder / f"img_{i:06d}.png"
        Image.fromarray(arr).save(p)
        made.append(p)
    for j in range(min(duplicates, len(made))):
        src = rng.choice(made)
        shutil.copyfile(src, src.with_name(f"dup_{j:04d}{src.suffix}"))
    for j in range(corrupt):
        (made[j % len(made)].parent / f"corrupt_{j:03d}.jpg").write_bytes(b"not an image")
    return sum(1 for _ in out.rglob("*") if _.is_file())


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("out", type=Path)
    ap.add_argument("--images", type=int, default=500)
    ap.add_argument("--classes", type=int, default=5)
    ap.add_argument("--duplicates", type=int, default=10)
    ap.add_argument("--corrupt", type=int, default=3)
    ap.add_argument("--unlabeled", action="store_true")
    a = ap.parse_args()
    print("files:", make(a.out, a.images, a.classes, a.duplicates, a.corrupt, a.unlabeled))
