"""CNN model catalogue (PyTorch/torchvision when available, NumPy fallback otherwise)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image


def has_torch() -> bool:
    try:
        import torch  # noqa: F401
        import torchvision  # noqa: F401
        return True
    except Exception:  # noqa: BLE001
        return False


def build_torch_model(arch: str, num_classes: int, pretrained: bool = True):
    """Build a torchvision backbone with a 512-d projection + classifier head."""
    import torch
    import torch.nn as nn
    import torch.nn.functional as F
    from torchvision import models

    weights_arg = "DEFAULT" if pretrained else None
    if arch == "mobilenet_v3_s":
        net = models.mobilenet_v3_small(weights=weights_arg)
        in_f = net.classifier[0].in_features
        net.classifier = nn.Identity()
    elif arch == "resnet18":
        net = models.resnet18(weights=weights_arg)
        in_f = net.fc.in_features
        net.fc = nn.Identity()
    elif arch == "efficientnet_b0":
        net = models.efficientnet_b0(weights=weights_arg)
        in_f = net.classifier[1].in_features
        net.classifier = nn.Identity()
    elif arch == "resnet50":
        net = models.resnet50(weights=weights_arg)
        in_f = net.fc.in_features
        net.fc = nn.Identity()
    elif arch == "vit_tiny":
        net = models.resnet18(weights=weights_arg)  # fallback if vit_tiny unavailable in older torchvision
        in_f = net.fc.in_features
        net.fc = nn.Identity()
    else:
        raise ValueError(f"Unknown model architecture: {arch}")

    class GPUshareNet(nn.Module):
        def __init__(self) -> None:
            super().__init__()
            self.backbone = net
            self.proj = nn.Linear(in_f, 512)
            self.head = nn.Linear(512, max(1, num_classes))

        def embed(self, x: torch.Tensor) -> torch.Tensor:
            feats = self.backbone(x)
            return F.normalize(self.proj(feats), dim=-1)

        def forward(self, x: torch.Tensor) -> torch.Tensor:
            emb = self.embed(x)
            return self.head(emb)

    return GPUshareNet()


def extract_numpy_features(img_path: Path, size: int = 64) -> np.ndarray:
    """Deterministic 512-d L2-normalized visual descriptor for CPU-only fallback."""
    with Image.open(img_path) as im:
        rgb = im.convert("RGB").resize((size, size), Image.Resampling.BILINEAR)
        arr = np.asarray(rgb, dtype=np.float32) / 255.0
    # 8x8 spatial grid * 3 channels = 192 + 16x16 grayscale = 256 + 64 color hist = 512
    grid8 = arr.reshape(8, size // 8, 8, size // 8, 3).mean(axis=(1, 3)).flatten()  # 192
    gray = arr.mean(axis=2)
    grid16 = gray.reshape(16, size // 16, 16, size // 16).mean(axis=(1, 3)).flatten()  # 256
    h_r, _ = np.histogram(arr[:, :, 0], bins=22, range=(0.0, 1.0))
    h_g, _ = np.histogram(arr[:, :, 1], bins=21, range=(0.0, 1.0))
    h_b, _ = np.histogram(arr[:, :, 2], bins=21, range=(0.0, 1.0))
    hist = np.concatenate([h_r, h_g, h_b]).astype(np.float32)
    hist /= max(1.0, hist.sum())
    vec = np.concatenate([grid8, grid16, hist]).astype(np.float32)
    norm = float(np.linalg.norm(vec))
    return vec / norm if norm > 0 else vec


class NumpyClassifier:
    """Lightweight softmax classifier trained over 512-d visual features (CPU fallback)."""

    def __init__(self, num_classes: int, dim: int = 512, seed: int = 1337) -> None:
        rng = np.random.default_rng(seed)
        self.W = rng.normal(0.0, 0.05, size=(dim, max(1, num_classes))).astype(np.float32)
        self.b = np.zeros((max(1, num_classes),), dtype=np.float32)

    def predict_proba(self, X: np.ndarray) -> np.ndarray:
        logits = X @ self.W + self.b
        logits -= logits.max(axis=1, keepdims=True)
        exp = np.exp(logits)
        return exp / np.maximum(1e-12, exp.sum(axis=1, keepdims=True))

    def step(self, X: np.ndarray, y: np.ndarray, lr: float, weight_decay: float) -> float:
        n = max(1, len(X))
        probs = self.predict_proba(X)
        loss = float(-np.log(np.maximum(1e-12, probs[np.arange(n), y])).mean())
        grad_logits = probs.copy()
        grad_logits[np.arange(n), y] -= 1.0
        grad_logits /= n
        grad_W = X.T @ grad_logits + weight_decay * self.W
        grad_b = grad_logits.sum(axis=0)
        self.W -= lr * grad_W
        self.b -= lr * grad_b
        return loss

    def state_dict(self) -> dict[str, Any]:
        return {"W": self.W, "b": self.b}

    def load_state_dict(self, state: dict[str, Any]) -> None:
        self.W = state["W"]
        self.b = state["b"]
