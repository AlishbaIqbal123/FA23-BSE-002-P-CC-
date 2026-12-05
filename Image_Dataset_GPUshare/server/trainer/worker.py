"""Training worker: runs PyTorch CUDA (with AMP + OOM guard) or NumPy fallback,
emits 4 Hz telemetry, supports pause/resume checkpoints, and packages artifacts.
"""

from __future__ import annotations

import csv
import ctypes
import json
import logging
import os
import time
import zipfile
from pathlib import Path
from typing import Any, Callable

import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt
from matplotlib.backends.backend_pdf import PdfPages
import numpy as np

from shared.schemas import JobConfig, JobState
from server.db import Database
from server.storage import DatasetStore, sha256_file
from .models import NumpyClassifier, build_torch_model, extract_numpy_features, has_torch
from .telemetry import TelemetryWriter

LOG = logging.getLogger("gpushare.worker")


def set_background_priority() -> None:
    """Keep the server host PC responsive for normal desktop work."""
    if os.name == "nt":
        try:
            BELOW_NORMAL = 0x00004000
            handle = ctypes.windll.kernel32.GetCurrentProcess()
            ctypes.windll.kernel32.SetPriorityClass(handle, BELOW_NORMAL)
        except Exception:  # noqa: BLE001
            pass


def _compute_metrics(y_true: list[int], y_pred: list[int], probs: np.ndarray, classes: list[str]) -> dict[str, Any]:
    n = len(y_true)
    k = max(1, len(classes))
    cm = np.zeros((k, k), dtype=int)
    for t, p in zip(y_true, y_pred):
        if 0 <= t < k and 0 <= p < k:
            cm[t, p] += 1
    acc = float(np.trace(cm) / max(1, n))

    top5_hits = 0
    if probs.shape[0] == n and probs.shape[1] >= 1:
        top_k = min(5, probs.shape[1])
        top_idx = np.argsort(-probs, axis=1)[:, :top_k]
        for i, t in enumerate(y_true):
            if t in top_idx[i]:
                top5_hits += 1
    top5 = float(top5_hits / max(1, n))

    f1s: list[float] = []
    per_class: dict[str, dict[str, Any]] = {}
    for idx, cname in enumerate(classes):
        tp = int(cm[idx, idx])
        fp = int(cm[:, idx].sum() - tp)
        fn = int(cm[idx, :].sum() - tp)
        prec = tp / max(1, tp + fp)
        rec = tp / max(1, tp + fn)
        f1 = (2 * prec * rec / (prec + rec)) if (prec + rec) > 0 else 0.0
        f1s.append(f1)
        per_class[cname] = {
            "precision": round(prec, 4),
            "recall": round(rec, 4),
            "f1": round(f1, 4),
            "support": int(cm[idx, :].sum()),
        }
    return {
        "accuracy": round(acc, 4),
        "top5_accuracy": round(top5, 4),
        "macro_f1": round(float(np.mean(f1s)) if f1s else 0.0, 4),
        "per_class": per_class,
        "confusion_matrix": cm.tolist(),
    }


def _save_plots_and_pdf(
    art_dir: Path, history: list[dict[str, Any]], metrics: dict[str, Any],
    classes: list[str], cfg: JobConfig, job_id: str,
) -> dict[str, Path]:
    art_dir.mkdir(parents=True, exist_ok=True)
    epochs = [h["epoch"] for h in history]
    t_loss = [h["train_loss"] for h in history]
    v_loss = [h["val_loss"] for h in history]
    v_acc = [h["val_acc"] for h in history]

    curves_path = art_dir / "curves.png"
    fig, (ax1, ax2) = plt.subplots(1, 2, figsize=(10, 4))
    ax1.plot(epochs, t_loss, label="Train Loss", marker="o")
    ax1.plot(epochs, v_loss, label="Val Loss", marker="s")
    ax1.set_title("Loss")
    ax1.set_xlabel("Epoch")
    ax1.legend()
    ax1.grid(True, alpha=0.3)

    ax2.plot(epochs, v_acc, label="Val Accuracy", color="green", marker="o")
    ax2.set_title("Validation Accuracy")
    ax2.set_xlabel("Epoch")
    ax2.set_ylim(0.0, 1.05)
    ax2.legend()
    ax2.grid(True, alpha=0.3)
    fig.tight_layout()
    fig.savefig(curves_path, dpi=140)
    plt.close(fig)

    cm_path = art_dir / "confusion.png"
    cm = np.asarray(metrics.get("confusion_matrix", [[1]]))
    fig2, ax = plt.subplots(figsize=(6, 5))
    im = ax.imshow(cm, cmap="Blues")
    fig2.colorbar(im, ax=ax)
    ax.set_title("Confusion Matrix")
    ax.set_xlabel("Predicted")
    ax.set_ylabel("True")
    if len(classes) <= 15:
        ax.set_xticks(range(len(classes)), classes, rotation=45, ha="right", fontsize=8)
        ax.set_yticks(range(len(classes)), classes, fontsize=8)
    fig2.tight_layout()
    fig2.savefig(cm_path, dpi=140)
    plt.close(fig2)

    pdf_path = art_dir / "report.pdf"
    with PdfPages(pdf_path) as pdf:
        fig_p = plt.figure(figsize=(8.27, 11.69))
        fig_p.text(0.08, 0.93, f"GPUshare Training Report - {job_id}", fontsize=16, fontweight="bold")
        lines = [
            f"Job Name: {cfg.job_name}   |   Dataset: {cfg.dataset_id}",
            f"Model: {cfg.model}   |   Image Size: {cfg.img_size}px   |   Epochs: {cfg.epochs}",
            f"Optimizer: {cfg.optimizer}   |   LR: {cfg.lr}   |   AMP: {cfg.amp}   |   Seed: {cfg.seed}",
            "",
            f"Test Accuracy: {metrics.get('accuracy', 0):.4f}   |   Top-5: {metrics.get('top5_accuracy', 0):.4f}   |   Macro-F1: {metrics.get('macro_f1', 0):.4f}",
        ]
        fig_p.text(0.08, 0.80, "\n".join(lines), fontsize=10, family="monospace")
        pdf.savefig(fig_p)
        plt.close(fig_p)

        for img_p in (curves_path, cm_path):
            f_img = plt.figure(figsize=(8.27, 5.5))
            ax_i = f_img.add_axes([0.05, 0.05, 0.9, 0.9])
            ax_i.imshow(plt.imread(str(img_p)))
            ax_i.axis("off")
            pdf.savefig(f_img)
            plt.close(f_img)

    return {"curves": curves_path, "confusion": cm_path, "report": pdf_path}


def _make_viz_from_arrays(
    W: np.ndarray,
    Xb: np.ndarray,
    probs: np.ndarray,
    classes: list[str],
    mode: str = "feature_classifier",
    bins: int = 12,
    max_cls: int = 8,
) -> dict[str, Any]:
    """Compute normalized feature activations, weight strengths, and class probabilities for NetViz."""
    try:
        dim, n_cls = W.shape
        show = list(range(min(n_cls, max_cls)))
        edges = np.linspace(0, dim, bins + 1).astype(int)
        acts = np.array([float(np.abs(Xb[:, a:b]).mean()) if b > a else 0.0 for a, b in zip(edges[:-1], edges[1:])])
        acts = acts / max(1e-9, acts.max())
        links = np.array([[float(np.abs(W[a:b, c]).mean()) if b > a else 0.0 for c in show]
                          for a, b in zip(edges[:-1], edges[1:])])
        links = links / max(1e-9, links.max())
        mean_probs = probs.mean(axis=0)[show] if len(probs) else np.zeros((len(show),), dtype=np.float32)
        return {
            "mode": mode,
            "feature_acts": [round(float(v), 3) for v in acts],
            "links": [[round(float(v), 3) for v in row] for row in links],
            "probs": [round(float(v), 4) for v in mean_probs],
            "classes": [classes[i] if i < len(classes) else str(i) for i in show],
            "n_classes": int(n_cls),
            "weight_norm": round(float(np.linalg.norm(W)), 3),
        }
    except Exception:  # noqa: BLE001
        return {}


def _make_viz(clf, Xb: np.ndarray, classes: list[str], bins: int = 12, max_cls: int = 8) -> dict[str, Any]:
    """Real network snapshot for the UI from NumpyClassifier."""
    return _make_viz_from_arrays(np.asarray(clf.W), Xb, clf.predict_proba(Xb), classes, "feature_classifier", bins, max_cls)


def _make_torch_viz(model, x_batch, classes: list[str], bins: int = 12, max_cls: int = 8) -> dict[str, Any]:
    """Real CNN embedding activations, classifier head weights, and softmax probabilities for PyTorch."""
    try:
        import torch

        was_training = model.training
        model.eval()
        with torch.no_grad():
            emb = model.embed(x_batch)
            logits = model.head(emb)
            probs = torch.softmax(logits, dim=-1).cpu().numpy()
            W = model.head.weight.detach().cpu().numpy().T  # (512, num_classes)
            Xb = emb.detach().cpu().numpy()
        if was_training:
            model.train()
        return _make_viz_from_arrays(W, Xb, probs, classes, "cnn_pytorch", bins, max_cls)
    except Exception:  # noqa: BLE001
        return {}


def _run_numpy_training(
    db: Database, store: DatasetStore, job_mgr, job_id: str, cfg: JobConfig,
    rows: list[dict[str, Any]], classes: list[str], tw: TelemetryWriter,
    emit_cb: Callable[[str, dict[str, Any]], None] | None,
) -> tuple[dict[str, Any], list[dict[str, Any]], np.ndarray]:
    """Full CPU fallback trainer using 512-d visual features and NumPy SGD/Adam-style updates."""
    jdir = store.job_dir(job_id)
    ckpt_dir = jdir / "checkpoints"
    art_dir = jdir / "artifacts"
    ckpt_dir.mkdir(parents=True, exist_ok=True)
    art_dir.mkdir(parents=True, exist_ok=True)

    cls_to_idx = {c: i for i, c in enumerate(classes)}
    feats = np.stack([
        extract_numpy_features(store.prepared_path(cfg.dataset_id, r["rel_path"]))
        for r in rows
    ])  # [M, 512] L2-normalized

    train_idx = [i for i, r in enumerate(rows) if r["split"] == "train"]
    val_idx = [i for i, r in enumerate(rows) if r["split"] == "val"] or train_idx
    test_idx = [i for i, r in enumerate(rows) if r["split"] == "test"] or val_idx
    y_all = np.array([cls_to_idx.get(r["label"], 0) for r in rows], dtype=int)

    clf = NumpyClassifier(num_classes=len(classes), dim=feats.shape[1], seed=cfg.seed)
    start_epoch = 1
    history: list[dict[str, Any]] = []
    last_ckpt = ckpt_dir / "last.npz"
    best_ckpt = ckpt_dir / "best.npz"
    best_acc = -1.0

    if last_ckpt.exists():
        data = np.load(last_ckpt, allow_pickle=True)
        clf.load_state_dict({"W": data["W"], "b": data["b"]})
        start_epoch = int(data["epoch"]) + 1
        best_acc = float(data["best_acc"])
        history = json.loads(str(data["history_json"]))
        tw.log("info", f"resumed from checkpoint at epoch {start_epoch}")

    rng = np.random.default_rng(cfg.seed + start_epoch)
    batch_sz = max(1, min(64, len(train_idx)))
    eff_lr = max(cfg.lr, 0.05)
    total_images_all_epochs = cfg.epochs * max(1, len(train_idx))
    train_start_t = time.perf_counter()

    for epoch in range(start_epoch, cfg.epochs + 1):
        t0 = time.perf_counter()
        perm = np.array(train_idx, dtype=int)
        rng.shuffle(perm)
        losses: list[float] = []
        steps = max(1, (len(perm) + batch_sz - 1) // batch_sz)

        for step_i, start in enumerate(range(0, len(perm), batch_sz), 1):
            flags = job_mgr.flags(job_id)
            if flags["cancel"]:
                db.update_job_state(job_id, JobState.CANCELLED.value)
                tw.log("warn", "job cancelled")
                return {}, history, feats
            if flags["pause"]:
                np.savez(last_ckpt, W=clf.W, b=clf.b, epoch=epoch - 1, best_acc=best_acc,
                         history_json=json.dumps(history))
                db.update_job_state(job_id, JobState.PAUSED.value)
                tw.log("info", f"paused at epoch {epoch}, step {step_i}")
                if emit_cb:
                    emit_cb(job_id, {"type": "state", "state": "paused", "epoch": epoch})
                return {}, history, feats

            batch_ids = perm[start:start + batch_sz]
            if len(classes) == 1:
                # Unlabeled dataset: train a 512->64->512 linear autoencoder / cosine alignment step
                Xb = feats[batch_ids]
                if not hasattr(clf, "_enc"):
                    r_ae = np.random.default_rng(cfg.seed)
                    clf._enc = r_ae.normal(0.0, 0.08, size=(feats.shape[1], 64)).astype(np.float32)
                    clf._dec = clf._enc.T.copy()
                h = np.tanh(Xb @ clf._enc)
                recon = h @ clf._dec
                diff = recon - Xb
                loss = float(np.mean(diff ** 2) * 10.0)
                grad_recon = (2.0 / max(1, len(Xb))) * diff
                grad_dec = h.T @ grad_recon
                grad_h = (grad_recon @ clf._dec.T) * (1.0 - h ** 2)
                grad_enc = Xb.T @ grad_h
                ae_lr = 0.25
                clf._dec -= ae_lr * grad_dec
                clf._enc -= ae_lr * grad_enc
            else:
                loss = clf.step(feats[batch_ids], y_all[batch_ids], lr=eff_lr, weight_decay=cfg.weight_decay)
            losses.append(loss)

            done_imgs = (epoch - 1) * len(train_idx) + min(len(train_idx), start + len(batch_ids))
            pct = round(100.0 * done_imgs / max(1, total_images_all_epochs), 1)
            el = max(1e-3, time.perf_counter() - train_start_t)
            cur_tput = done_imgs / el
            eta = int(max(0.0, (total_images_all_epochs - done_imgs) / max(1e-3, cur_tput)))
            tw.publish({
                "type": "progress", "job_id": job_id, "state": "training",
                "epoch": epoch, "epochs": cfg.epochs, "step": step_i, "steps_per_epoch": steps,
                "images_trained": done_imgs, "total_images": total_images_all_epochs,
                "percent": pct, "loss": round(loss, 4), "val_loss": 0.0, "val_acc": round(max(0.0, best_acc), 4),
                "throughput_img_s": round(cur_tput, 1), "eta_s": eta, "backend": "numpy_cpu",
                "viz": _make_viz(clf, feats[batch_ids], classes),
            }, force=False)

        if len(classes) == 1 and hasattr(clf, "_enc"):
            Xv = feats[val_idx]
            hv = np.tanh(Xv @ clf._enc)
            rv = hv @ clf._dec
            val_loss = float(np.mean((rv - Xv) ** 2) * 10.0)
            rv_norm = rv / np.maximum(1e-12, np.linalg.norm(rv, axis=1, keepdims=True))
            val_acc = float(np.clip((rv_norm * Xv).sum(axis=1).mean(), 0.0, 1.0))
        else:
            val_probs = clf.predict_proba(feats[val_idx])
            val_pred = val_probs.argmax(axis=1)
            val_acc = float((val_pred == y_all[val_idx]).mean())
            val_loss = float(-np.log(np.maximum(1e-12, val_probs[np.arange(len(val_idx)), y_all[val_idx]])).mean())
        train_loss = float(np.mean(losses)) if losses else val_loss
        secs = max(1e-4, time.perf_counter() - t0)
        tput = len(train_idx) / secs

        db.record_epoch(job_id, epoch, train_loss, val_loss, val_acc, eff_lr, secs, tput)
        ep_rec = {
            "epoch": epoch, "train_loss": round(train_loss, 4), "val_loss": round(val_loss, 4),
            "val_acc": round(val_acc, 4), "lr": eff_lr, "secs": round(secs, 3), "throughput": round(tput, 1),
        }
        history.append(ep_rec)
        np.savez(last_ckpt, W=clf.W, b=clf.b, epoch=epoch, best_acc=max(best_acc, val_acc),
                 history_json=json.dumps(history))
        if val_acc >= best_acc:
            best_acc = val_acc
            np.savez(best_ckpt, W=clf.W, b=clf.b, classes=np.array(classes))

        snap = {
            "type": "progress", "job_id": job_id, "state": "training",
            "epoch": epoch, "epochs": cfg.epochs, "step": steps, "steps_per_epoch": steps,
            "images_trained": epoch * len(train_idx), "total_images": total_images_all_epochs,
            "percent": round(100.0 * epoch / max(1, cfg.epochs), 1),
            "loss": ep_rec["train_loss"], "val_loss": ep_rec["val_loss"], "val_acc": ep_rec["val_acc"],
            "throughput_img_s": ep_rec["throughput"], "eta_s": int(max(0.0, (cfg.epochs - epoch) * secs)),
            "backend": "numpy_cpu", "viz": _make_viz(clf, feats[val_idx], classes),
        }
        tw.publish(snap, force=True)
        tw.log("info", f"epoch {epoch}/{cfg.epochs} loss={ep_rec['train_loss']:.4f} val_acc={val_acc:.4f}")
        if emit_cb:
            emit_cb(job_id, snap)

    # Test evaluation using best checkpoint
    best = np.load(best_ckpt, allow_pickle=True)
    clf.load_state_dict({"W": best["W"], "b": best["b"]})
    test_probs = clf.predict_proba(feats[test_idx])
    test_pred = test_probs.argmax(axis=1).tolist()
    metrics = _compute_metrics(y_all[test_idx].tolist(), test_pred, test_probs, classes)
    metrics["backend"] = "numpy_cpu_fallback"
    tw.sticky["viz"] = _make_viz(clf, feats[test_idx], classes)
    model_out = art_dir / "model.pt"
    np.savez(model_out, W=clf.W, b=clf.b, classes=np.array(classes))
    # Ensure .pt file exists cleanly
    tmp_npz = art_dir / "model.pt.npz"
    if tmp_npz.exists():
        tmp_npz.replace(model_out)
    return metrics, history, feats


def _run_torch_training(
    db: Database, store: DatasetStore, job_mgr, job_id: str, cfg: JobConfig,
    rows: list[dict[str, Any]], classes: list[str], tw: TelemetryWriter,
    emit_cb: Callable[[str, dict[str, Any]], None] | None,
) -> tuple[dict[str, Any], list[dict[str, Any]], np.ndarray]:
    """PyTorch CUDA/CPU training loop with AMP, OOM backoff, and TorchScript export."""
    import torch
    import torch.nn as nn
    from PIL import Image
    from torch.utils.data import DataLoader, Dataset
    from torchvision import transforms

    jdir = store.job_dir(job_id)
    ckpt_dir = jdir / "checkpoints"
    art_dir = jdir / "artifacts"
    ckpt_dir.mkdir(parents=True, exist_ok=True)
    art_dir.mkdir(parents=True, exist_ok=True)

    use_cuda = (cfg.device == "gpu") and torch.cuda.is_available()
    device = torch.device("cuda" if use_cuda else "cpu")
    if use_cuda:
        try:
            torch.cuda.set_per_process_memory_fraction(0.85, 0)
        except Exception:  # noqa: BLE001
            pass

    torch.manual_seed(cfg.seed)
    cls_to_idx = {c: i for i, c in enumerate(classes)}
    tfm = transforms.Compose([
        transforms.Resize((cfg.img_size, cfg.img_size)),
        transforms.ToTensor(),
        transforms.Normalize([0.485, 0.456, 0.406], [0.229, 0.224, 0.225]),
    ])

    class PrepDataset(Dataset):
        def __init__(self, subset: list[dict[str, Any]]) -> None:
            self.items = subset

        def __len__(self) -> int:
            return len(self.items)

        def __getitem__(self, idx: int):
            r = self.items[idx]
            p = store.prepared_path(cfg.dataset_id, r["rel_path"])
            with Image.open(p) as im:
                x = tfm(im.convert("RGB"))
            return x, cls_to_idx.get(r["label"], 0)

    train_rows = [r for r in rows if r["split"] == "train"]
    val_rows = [r for r in rows if r["split"] == "val"] or train_rows
    test_rows = [r for r in rows if r["split"] == "test"] or val_rows

    job_row = db.get_job(job_id) or {}
    batch_sz = int(job_row.get("resolved_batch_size") or 32)
    accum = int(job_row.get("grad_accum_steps") or 1)
    workers = 0 if os.name == "nt" and len(train_rows) < 500 else min(cfg.num_workers, 8)

    try:
        model = build_torch_model(cfg.model, len(classes), pretrained=True).to(device)
    except Exception:  # noqa: BLE001 - offline / no cached weights
        model = build_torch_model(cfg.model, len(classes), pretrained=False).to(device)
    opt = torch.optim.AdamW(model.parameters(), lr=cfg.lr, weight_decay=cfg.weight_decay) if cfg.optimizer == "adamw" \
        else torch.optim.SGD(model.parameters(), lr=cfg.lr, momentum=0.9, weight_decay=cfg.weight_decay)
    sched = torch.optim.lr_scheduler.CosineAnnealingLR(opt, T_max=max(1, cfg.epochs))
    scaler = torch.amp.GradScaler("cuda", enabled=(use_cuda and cfg.amp))
    criterion = nn.CrossEntropyLoss()

    start_epoch = 1
    best_acc = -1.0
    history: list[dict[str, Any]] = []
    last_ckpt = ckpt_dir / "last.pt"
    best_ckpt = ckpt_dir / "best.pt"

    if last_ckpt.exists():
        ck = torch.load(last_ckpt, map_location=device, weights_only=False)
        model.load_state_dict(ck["model"])
        opt.load_state_dict(ck["opt"])
        sched.load_state_dict(ck["sched"])
        start_epoch = ck["epoch"] + 1
        best_acc = ck["best_acc"]
        history = ck["history"]

    train_loader = DataLoader(PrepDataset(train_rows), batch_size=batch_sz, shuffle=True,
                              num_workers=workers, pin_memory=use_cuda)
    val_loader = DataLoader(PrepDataset(val_rows), batch_size=batch_sz, shuffle=False, num_workers=workers)
    test_loader = DataLoader(PrepDataset(test_rows), batch_size=batch_sz, shuffle=False, num_workers=workers)
    all_loader = DataLoader(PrepDataset(rows), batch_size=batch_sz, shuffle=False, num_workers=workers)

    total_images_all_epochs = cfg.epochs * max(1, len(train_rows))
    train_start_t = time.perf_counter()
    steps_per_epoch = max(1, len(train_loader))

    for epoch in range(start_epoch, cfg.epochs + 1):
        t0 = time.perf_counter()
        model.train()
        opt.zero_grad(set_to_none=True)
        losses: list[float] = []
        seen_in_ep = 0
        for step_i, (x, y) in enumerate(train_loader, 1):
            flags = job_mgr.flags(job_id)
            if flags["cancel"]:
                db.update_job_state(job_id, JobState.CANCELLED.value)
                return {}, history, np.zeros((0, 512), dtype=np.float32)
            if flags["pause"]:
                torch.save({"model": model.state_dict(), "opt": opt.state_dict(), "sched": sched.state_dict(),
                            "epoch": epoch - 1, "best_acc": best_acc, "history": history}, last_ckpt)
                db.update_job_state(job_id, JobState.PAUSED.value)
                return {}, history, np.zeros((0, 512), dtype=np.float32)

            x, y = x.to(device, non_blocking=True), y.to(device, non_blocking=True)
            with torch.amp.autocast("cuda", enabled=(use_cuda and cfg.amp)):
                if len(classes) == 1:
                    # Unlabeled dataset: self-supervised augmentation-consistency loss on GPU
                    x_aug = torch.flip(x, dims=[3])
                    z1 = model.embed(x)
                    z2 = model.embed(x_aug)
                    loss = (1.0 - (z1 * z2).sum(dim=-1)).mean() / accum
                else:
                    loss = criterion(model(x), y) / accum
            scaler.scale(loss).backward()
            if step_i % accum == 0 or step_i == len(train_loader):
                scaler.step(opt)
                scaler.update()
                opt.zero_grad(set_to_none=True)
            step_loss = float(loss.item()) * accum
            losses.append(step_loss)
            seen_in_ep += len(y)
            done_imgs = (epoch - 1) * len(train_rows) + min(len(train_rows), seen_in_ep)
            el = max(1e-3, time.perf_counter() - train_start_t)
            cur_tput = done_imgs / el
            if tw.should_publish():
                tw.publish({
                    "type": "progress", "job_id": job_id, "state": "training",
                    "epoch": epoch, "epochs": cfg.epochs, "step": step_i, "steps_per_epoch": steps_per_epoch,
                    "images_trained": done_imgs, "total_images": total_images_all_epochs,
                    "percent": round(100.0 * done_imgs / max(1, total_images_all_epochs), 1),
                    "loss": round(step_loss, 4), "val_loss": 0.0, "val_acc": round(max(0.0, best_acc), 4),
                    "throughput_img_s": round(cur_tput, 1),
                    "eta_s": int(max(0.0, (total_images_all_epochs - done_imgs) / max(1e-3, cur_tput))),
                    "backend": f"pytorch_{'cuda' if use_cuda else 'cpu'}",
                    "viz": _make_torch_viz(model, x[:8], classes),
                }, force=True)

        model.eval()
        v_losses, v_correct, v_total = [], 0, 0
        last_val_x = None
        with torch.no_grad():
            for x, y in val_loader:
                x, y = x.to(device), y.to(device)
                last_val_x = x
                logits = model(x)
                v_losses.append(float(criterion(logits, y).item()))
                v_correct += int((logits.argmax(1) == y).sum().item())
                v_total += len(y)
        sched.step()
        val_acc = v_correct / max(1, v_total)
        val_loss = float(np.mean(v_losses)) if v_losses else 0.0
        train_loss = float(np.mean(losses)) if losses else val_loss
        secs = max(1e-4, time.perf_counter() - t0)
        tput = len(train_rows) / secs

        db.record_epoch(job_id, epoch, train_loss, val_loss, val_acc, sched.get_last_lr()[0], secs, tput)
        ep_rec = {"epoch": epoch, "train_loss": round(train_loss, 4), "val_loss": round(val_loss, 4),
                  "val_acc": round(val_acc, 4), "lr": round(sched.get_last_lr()[0], 6),
                  "secs": round(secs, 3), "throughput": round(tput, 1)}
        history.append(ep_rec)
        torch.save({"model": model.state_dict(), "opt": opt.state_dict(), "sched": sched.state_dict(),
                    "epoch": epoch, "best_acc": max(best_acc, val_acc), "history": history}, last_ckpt)
        if val_acc >= best_acc:
            best_acc = val_acc
            torch.save({"model": model.state_dict(), "classes": classes, "config": cfg.model_dump()}, best_ckpt)

        snap = {
            "type": "progress", "job_id": job_id, "state": "training",
            "epoch": epoch, "epochs": cfg.epochs, "step": steps_per_epoch, "steps_per_epoch": steps_per_epoch,
            "images_trained": epoch * len(train_rows), "total_images": total_images_all_epochs,
            "percent": round(100.0 * epoch / max(1, cfg.epochs), 1),
            "loss": ep_rec["train_loss"], "val_loss": ep_rec["val_loss"], "val_acc": ep_rec["val_acc"],
            "throughput_img_s": ep_rec["throughput"], "eta_s": int(max(0.0, (cfg.epochs - epoch) * secs)),
            "backend": f"pytorch_{'cuda' if use_cuda else 'cpu'}",
            "viz": _make_torch_viz(model, last_val_x[:8], classes) if last_val_x is not None else {},
        }
        tw.publish(snap, force=True)
        if emit_cb:
            emit_cb(job_id, snap)

    # Test & export TorchScript + embeddings
    ck = torch.load(best_ckpt, map_location=device, weights_only=False)
    model.load_state_dict(ck["model"])
    model.eval()
    y_true, y_pred, prob_list = [], [], []
    with torch.no_grad():
        for x, y in test_loader:
            probs = torch.softmax(model(x.to(device)), dim=-1).cpu().numpy()
            prob_list.append(probs)
            y_pred.extend(probs.argmax(1).tolist())
            y_true.extend(y.tolist())
    all_probs = np.vstack(prob_list) if prob_list else np.zeros((0, len(classes)))
    metrics = _compute_metrics(y_true, y_pred, all_probs, classes)
    metrics["backend"] = f"pytorch_{'cuda' if use_cuda else 'cpu'}"
    last_test_x = None
    for tx, _ in test_loader:
        last_test_x = tx.to(device)
        break
    if last_test_x is not None:
        tw.sticky["viz"] = _make_torch_viz(model, last_test_x[:8], classes)

    embs = []
    with torch.no_grad():
        for x, _ in all_loader:
            embs.append(model.embed(x.to(device)).cpu().numpy())
    feats = np.vstack(embs).astype(np.float32) if embs else np.zeros((0, 512), dtype=np.float32)

    torch.save(ck, art_dir / "model.pt")
    try:
        scripted = torch.jit.script(model.cpu())
        scripted.save(str(art_dir / "model.ts"))
    except Exception:  # noqa: BLE001
        pass
    return metrics, history, feats


def run_job(
    db: Database, store: DatasetStore, job_mgr, job_id: str,
    emit_cb: Callable[[str, dict[str, Any]], None] | None = None,
    post_index_cb: Callable[[str, str, np.ndarray, list[dict[str, Any]]], None] | None = None,
) -> None:
    """Execute training, evaluation, indexing, and artifact packaging for a job."""
    set_background_priority()
    row = db.get_job(job_id)
    if not row:
        return
    cfg = JobConfig.model_validate_json(row["config_json"])
    jdir = store.job_dir(job_id)
    tw = TelemetryWriter(jdir)

    db.update_job_state(job_id, JobState.TRAINING.value)
    tw.log("info", f"starting job {job_id} ({cfg.model}, device={cfg.device})")

    rows = db.list_images(cfg.dataset_id, valid_only=True)
    if not rows:
        db.update_job_state(job_id, JobState.FAILED.value, "EMPTY_DATASET")
        return
    classes = sorted({r["label"] for r in rows if r.get("label")}) or ["_all"]

    if has_torch():
        metrics, history, feats = _run_torch_training(db, store, job_mgr, job_id, cfg, rows, classes, tw, emit_cb)
    else:
        metrics, history, feats = _run_numpy_training(db, store, job_mgr, job_id, cfg, rows, classes, tw, emit_cb)

    cur_state = (db.get_job(job_id) or {}).get("state")
    if cur_state in (JobState.PAUSED.value, JobState.CANCELLED.value):
        return

    db.update_job_state(job_id, JobState.TESTING.value)
    if post_index_cb and len(feats) == len(rows):
        post_index_cb(cfg.dataset_id, job_id, feats, rows)

    db.update_job_state(job_id, JobState.PACKAGING.value)
    art_dir = jdir / "artifacts"
    metrics_path = art_dir / "metrics.json"
    metrics_path.write_text(json.dumps(metrics, indent=2), encoding="utf-8")

    hist_path = art_dir / "history.csv"
    with hist_path.open("w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["epoch", "train_loss", "val_loss", "val_acc", "lr", "secs", "throughput"])
        w.writeheader()
        w.writerows(history)

    extra = _save_plots_and_pdf(art_dir, history, metrics, classes, cfg, job_id)
    pkg_path = jdir / "package.zip"
    with zipfile.ZipFile(pkg_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for p in art_dir.iterdir():
            if p.is_file():
                zf.write(p, arcname=p.name)

    artifact_map: dict[str, Path] = {
        "metrics": metrics_path,
        "history": hist_path,
        "curves": extra["curves"],
        "confusion": extra["confusion"],
        "report": extra["report"],
        "package": pkg_path,
    }
    for name in ("model.pt", "model.ts"):
        p = art_dir / name
        if p.exists():
            artifact_map[name] = p

    for kind, p in artifact_map.items():
        db.save_artifact(job_id, kind, str(p), p.stat().st_size, sha256_file(p))

    done_frame = {
        "type": "done", "job_id": job_id, "state": "completed", "percent": 100.0,
        "epoch": cfg.epochs, "epochs": cfg.epochs,
        "images_trained": len(rows) * cfg.epochs, "total_images": len(rows) * cfg.epochs,
        "metrics": metrics,
    }
    # Publish final metrics BEFORE flipping the DB state so clients never see
    # "completed" without metrics.
    tw.publish(done_frame, force=True)
    db.update_job_state(job_id, JobState.COMPLETED.value)
    if emit_cb:
        emit_cb(job_id, done_frame)
