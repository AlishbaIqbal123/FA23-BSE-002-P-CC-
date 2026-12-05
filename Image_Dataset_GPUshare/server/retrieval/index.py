"""Embedding index (FAISS IndexFlatIP with NumPy/PyTorch exact cosine fallback)
and 4-tier query image matching (exact, near_duplicate, same_class_strong, same_class_weak).
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image

try:
    import faiss  # type: ignore
except ImportError:
    faiss = None

from server.prep import compute_dhash_from_bytes, dhash_hamming
from server.storage import DatasetStore, sha256_bytes
from server.trainer.models import build_torch_model, extract_numpy_features, has_torch
from shared.schemas import JobConfig


def save_index(store: DatasetStore, dataset_id: str, job_id: str, feats: np.ndarray, rows: list[dict[str, Any]]) -> Path:
    idx_dir = store.ds_dir(dataset_id) / "index" / job_id
    idx_dir.mkdir(parents=True, exist_ok=True)
    norms = np.linalg.norm(feats, axis=1, keepdims=True)
    feats_norm = (feats / np.maximum(1e-12, norms)).astype(np.float32)
    np.save(idx_dir / "embeddings.npy", feats_norm)

    id_map = [
        {"rel_path": r["rel_path"], "sha256": r["sha256"], "dhash": r.get("dhash", ""), "label": r.get("label", "")}
        for r in rows
    ]
    (idx_dir / "id_map.json").write_text(json.dumps(id_map), encoding="utf-8")

    if faiss is not None and len(feats_norm) > 0:
        index = faiss.IndexFlatIP(feats_norm.shape[1])
        index.add(feats_norm)
        faiss.write_index(index, str(idx_dir / "faiss.index"))
    return idx_dir


def _embed_and_predict_query(
    store: DatasetStore, job_id: str, cfg: JobConfig, classes: list[str], raw_bytes: bytes,
) -> tuple[np.ndarray, str, float]:
    """Return (unit_embedding_512, predicted_label, confidence)."""
    import io
    jdir = store.job_dir(job_id)
    art_pt = jdir / "artifacts" / "model.pt"

    if has_torch() and art_pt.exists():
        import torch
        from torchvision import transforms
        ck = torch.load(art_pt, map_location="cpu", weights_only=False)
        if isinstance(ck, dict) and "model" in ck:
            model = build_torch_model(cfg.model, len(classes), pretrained=False)
            model.load_state_dict(ck["model"])
            model.eval()
            tfm = transforms.Compose([
                transforms.Resize((cfg.img_size, cfg.img_size)),
                transforms.ToTensor(),
                transforms.Normalize([0.485, 0.456, 0.406], [0.229, 0.224, 0.225]),
            ])
            with Image.open(io.BytesIO(raw_bytes)) as im:
                x = tfm(im.convert("RGB")).unsqueeze(0)
            with torch.no_grad():
                emb = model.embed(x).squeeze(0).numpy().astype(np.float32)
                probs = torch.softmax(model(x), dim=-1).squeeze(0).numpy()
            best_i = int(probs.argmax())
            return emb, classes[best_i] if best_i < len(classes) else "", float(probs[best_i])

    # NumPy CPU fallback
    tmp_q = jdir / "query_tmp.png"
    with Image.open(io.BytesIO(raw_bytes)) as im:
        im.convert("RGB").save(tmp_q, "PNG")
    emb = extract_numpy_features(tmp_q)
    tmp_q.unlink(missing_ok=True)
    if art_pt.exists():
        data = np.load(art_pt, allow_pickle=True)
        W, b = data["W"], data["b"]
        logits = emb @ W + b
        logits -= logits.max()
        probs = np.exp(logits) / np.maximum(1e-12, np.exp(logits).sum())
        best_i = int(probs.argmax())
        return emb, classes[best_i] if best_i < len(classes) else "", float(probs[best_i])
    return emb, "", 0.0


def query_dataset(
    db, store: DatasetStore, job_id: str, filename: str, raw_bytes: bytes,
    top_k: int = 10, tau_high: float = 0.82, tau_low: float = 0.65, phash_hamming: int = 6,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    job = db.get_job(job_id)
    if not job:
        raise KeyError(f"Job {job_id} not found")
    cfg = JobConfig.model_validate_json(job["config_json"])
    idx_dir = store.ds_dir(cfg.dataset_id) / "index" / job_id
    emb_path = idx_dir / "embeddings.npy"
    map_path = idx_dir / "id_map.json"
    if not emb_path.exists() or not map_path.exists():
        raise FileNotFoundError("Retrieval index not built for this job")

    feats = np.load(emb_path)
    id_map: list[dict[str, Any]] = json.loads(map_path.read_text(encoding="utf-8"))
    classes = sorted({r["label"] for r in id_map if r.get("label")}) or ["_all"]

    q_sha = sha256_bytes(raw_bytes)
    q_dhash, _, _ = compute_dhash_from_bytes(raw_bytes)
    q_vec, pred_label, pred_conf = _embed_and_predict_query(store, job_id, cfg, classes, raw_bytes)

    if len(feats) == 0:
        scores = np.zeros((0,), dtype=np.float32)
    elif faiss is not None and (idx_dir / "faiss.index").exists():
        index = faiss.read_index(str(idx_dir / "faiss.index"))
        d, idx = index.search(q_vec.reshape(1, -1).astype(np.float32), len(id_map))
        scores = np.zeros(len(id_map), dtype=np.float32)
        for pos, sc in zip(idx[0], d[0]):
            if pos >= 0:
                scores[pos] = float(sc)
    else:
        scores = (feats @ q_vec).astype(np.float32)

    counts = {"exact": 0, "near_duplicate": 0, "same_class_strong": 0, "same_class_weak": 0}
    all_matches: list[dict[str, Any]] = []

    for i, item in enumerate(id_map):
        sc = float(scores[i])
        if item["sha256"] == q_sha:
            tier = "exact"
        elif dhash_hamming(q_dhash, item.get("dhash", "")) <= phash_hamming:
            tier = "near_duplicate"
        elif sc >= tau_high:
            tier = "same_class_strong"
        elif sc >= tau_low:
            tier = "same_class_weak"
        else:
            continue
        counts[tier] += 1
        all_matches.append({
            "rel_path": item["rel_path"],
            "label": item.get("label", ""),
            "score": round(sc, 4),
            "tier": tier,
        })

    all_matches.sort(key=lambda m: ({"exact": 3, "near_duplicate": 2, "same_class_strong": 1, "same_class_weak": 0}[m["tier"]], m["score"]), reverse=True)
    for r_idx, m in enumerate(all_matches[:top_k], 1):
        m["rank"] = r_idx

    total_matched = counts["exact"] + counts["near_duplicate"] + counts["same_class_strong"]
    return {
        "query_file": filename,
        "dataset_id": cfg.dataset_id,
        "dataset_size": len(id_map),
        "decision": "MATCH_FOUND" if total_matched > 0 or counts["same_class_weak"] > 0 else "NO_MATCH",
        "prediction": {"label": pred_label, "confidence": round(pred_conf, 4)},
        "counts": {**counts, "total_matched": total_matched},
        "matches": all_matches[:top_k],
        "thresholds": {"tau_high": tau_high, "tau_low": tau_low, "phash_hamming": phash_hamming},
        "job_id": job_id,
        "query_ms": round((time.perf_counter() - t0) * 1000.0, 2),
    }
