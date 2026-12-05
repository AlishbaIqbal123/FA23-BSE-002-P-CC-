"""Bounded CPU vs GPU comparison runner (2,000 images x 2 epochs)."""

from __future__ import annotations

import json
import os
import time
import uuid
from pathlib import Path
from typing import Any

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
import numpy as np

from shared.schemas import JobConfig
from .db import Database
from .storage import DatasetStore
from .trainer.models import NumpyClassifier, build_torch_model, extract_numpy_features, has_torch


def run_benchmark_probe(
    db: Database, store: DatasetStore, cfg: JobConfig, max_images: int = 2000, probe_epochs: int = 2,
) -> dict[str, Any]:
    """Run a fair bounded probe on CPU and (if available) GPU with identical seed and subset."""
    rows = db.list_images(cfg.dataset_id, valid_only=True)
    if not rows:
        raise ValueError("EMPTY_DATASET")

    subset = rows[:min(len(rows), max_images)]
    classes = sorted({r["label"] for r in subset if r.get("label")}) or ["_all"]
    cls_to_idx = {c: i for i, c in enumerate(classes)}
    y_all = np.array([cls_to_idx.get(r["label"], 0) for r in subset], dtype=int)

    results: list[dict[str, Any]] = []
    devices_to_test = ["cpu"]
    if has_torch():
        import torch
        if torch.cuda.is_available():
            devices_to_test.append("gpu")

    for dev in devices_to_test:
        t0 = time.perf_counter()
        if has_torch():
            import torch
            import torch.nn as nn
            from PIL import Image
            from torch.utils.data import DataLoader, TensorDataset
            from torchvision import transforms

            torch.manual_seed(cfg.seed)
            tfm = transforms.Compose([
                transforms.Resize((cfg.img_size, cfg.img_size)),
                transforms.ToTensor(),
            ])
            xs = []
            for r in subset:
                with Image.open(store.prepared_path(cfg.dataset_id, r["rel_path"])) as im:
                    xs.append(tfm(im.convert("RGB")))
            X = torch.stack(xs)
            Y = torch.tensor(y_all, dtype=torch.long)
            loader = DataLoader(TensorDataset(X, Y), batch_size=min(32, len(subset)), shuffle=True)

            target = torch.device("cuda" if dev == "gpu" else "cpu")
            model = build_torch_model(cfg.model, len(classes), pretrained=False).to(target)
            opt = torch.optim.AdamW(model.parameters(), lr=cfg.lr)
            crit = nn.CrossEntropyLoss()

            if dev == "gpu":
                torch.cuda.reset_peak_memory_stats()
            t_train = time.perf_counter()
            correct, total = 0, 0
            for _ in range(probe_epochs):
                for bx, by in loader:
                    bx, by = bx.to(target), by.to(target)
                    opt.zero_grad(set_to_none=True)
                    out = model(bx)
                    loss = crit(out, by)
                    loss.backward()
                    opt.step()
                    correct += int((out.argmax(1) == by).sum().item())
                    total += len(by)
            wall = max(1e-4, time.perf_counter() - t_train)
            peak_mb = round(torch.cuda.max_memory_allocated() / (1024 * 1024), 1) if dev == "gpu" else 0.0
            dev_name = torch.cuda.get_device_name(0) if dev == "gpu" else "Workstation CPU (PyTorch)"
            acc = correct / max(1, total)
        else:
            feats = np.stack([extract_numpy_features(store.prepared_path(cfg.dataset_id, r["rel_path"])) for r in subset])
            clf = NumpyClassifier(num_classes=len(classes), dim=feats.shape[1], seed=cfg.seed)
            t_train = time.perf_counter()
            for _ in range(probe_epochs):
                clf.step(feats, y_all, lr=0.05, weight_decay=cfg.weight_decay)
            wall = max(1e-4, time.perf_counter() - t_train)
            probs = clf.predict_proba(feats)
            acc = float((probs.argmax(1) == y_all).mean())
            peak_mb = round(feats.nbytes / (1024 * 1024), 2)
            dev_name = "CPU Fallback (NumPy)"

        tput = (len(subset) * probe_epochs) / wall
        exp_id = f"exp-{uuid.uuid4().hex[:8]}"
        db.save_experiment(
            experiment_id=exp_id, job_id=None, device=dev, device_name=dev_name,
            throughput=round(tput, 2), wall_clock=round(wall, 4), peak_mem_mb=peak_mb,
            accuracy=round(acc, 4), config_json=cfg.model_dump_json(),
        )
        results.append({
            "experiment_id": exp_id, "device": dev, "device_name": dev_name,
            "images": len(subset), "epochs": probe_epochs, "wall_clock_s": round(wall, 4),
            "throughput_img_s": round(tput, 2), "peak_mem_mb": peak_mb, "accuracy": round(acc, 4),
        })

    out_dir = store.root / "experiments"
    out_dir.mkdir(parents=True, exist_ok=True)
    speedup = 1.0
    if len(results) == 2 and results[1]["wall_clock_s"] > 0:
        speedup = round(results[0]["wall_clock_s"] / results[1]["wall_clock_s"], 2)

    chart_path = out_dir / "speedup.png"
    fig, ax = plt.subplots(figsize=(6, 3.6))
    ax.bar([r["device"].upper() for r in results], [r["throughput_img_s"] for r in results], color=["#64748b", "#10b981"][:len(results)])
    ax.set_ylabel("Throughput (img/s)")
    ax.set_title(f"CPU vs GPU Comparison ({len(subset)} imgs x {probe_epochs} ep, speedup={speedup}x)")
    fig.tight_layout()
    fig.savefig(chart_path, dpi=130)
    plt.close(fig)

    summary = {"results": results, "speedup": speedup, "chart_path": str(chart_path)}
    (out_dir / "comparison.json").write_text(json.dumps(summary, indent=2), encoding="utf-8")
    return summary
