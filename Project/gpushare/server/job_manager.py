"""GPU capability probe, memory-adaptive batching, and persisted FIFO job queue."""

from __future__ import annotations

import json
import logging
import math
import queue
import threading
import uuid
from typing import Any, Callable

from shared.schemas import JobConfig, JobState, can_transition
from .db import Database

LOG = logging.getLogger("gpushare.jobs")

# Calibrated minimum VRAM (MB) and per-sample activation cost (MB @ 224 px, AMP on).
MODEL_SPECS: dict[str, dict[str, Any]] = {
    "mobilenet_v3_s": {"label": "MobileNetV3-Small", "min_vram_mb": 2048, "weights_mb": 12, "per_sample_mb": 8.0},
    "resnet18":       {"label": "ResNet-18",         "min_vram_mb": 3200, "weights_mb": 45, "per_sample_mb": 18.0},
    "efficientnet_b0":{"label": "EfficientNet-B0",   "min_vram_mb": 3800, "weights_mb": 22, "per_sample_mb": 22.0},
    "vit_tiny":       {"label": "ViT-Tiny/16",       "min_vram_mb": 4800, "weights_mb": 24, "per_sample_mb": 26.0},
    "resnet50":       {"label": "ResNet-50",         "min_vram_mb": 6400, "weights_mb": 98, "per_sample_mb": 36.0},
}


_GPU_PROBE_CACHE: dict[str, Any] | None = None


def _detect_adapter_name() -> str:
    """Best-effort hardware GPU name via nvidia-smi or Windows CIM (cached)."""
    import os
    import subprocess
    flags = 0x08000000 if os.name == "nt" else 0
    try:
        p = subprocess.run(
            ["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader"],
            capture_output=True, text=True, timeout=2.0, creationflags=flags,
        )
        if p.returncode == 0 and p.stdout.strip():
            return f"NVIDIA {p.stdout.strip().splitlines()[0]} (install CUDA PyTorch to enable)"
    except Exception:  # noqa: BLE001
        pass
    if os.name == "nt":
        try:
            p = subprocess.run(
                ["powershell", "-NoProfile", "-Command",
                 "(Get-CimInstance Win32_VideoController | Select-Object -ExpandProperty Name) -join ', '"],
                capture_output=True, text=True, timeout=3.0, creationflags=flags,
            )
            if p.returncode == 0 and p.stdout.strip():
                return f"{p.stdout.strip()} (No CUDA — CPU Mode)"
        except Exception:  # noqa: BLE001
            pass
    return "CPU Mode (No CUDA GPU)"


def probe_gpu() -> dict[str, Any]:
    """Detect NVIDIA CUDA GPU or fall back cleanly to CPU capabilities."""
    global _GPU_PROBE_CACHE
    try:
        import torch  # type: ignore
        if torch.cuda.is_available():
            props = torch.cuda.get_device_properties(0)
            total_mb = int(props.total_memory // (1024 * 1024))
            try:
                free_b, _ = torch.cuda.mem_get_info(0)
                free_mb = int(free_b // (1024 * 1024))
            except Exception:  # noqa: BLE001
                free_mb = int(total_mb * 0.85)
            return {
                "cuda": True,
                "gpu_name": props.name,
                "vram_total_mb": total_mb,
                "vram_free_mb": free_mb,
                "torch_version": torch.__version__,
                "cuda_version": getattr(torch.version, "cuda", "") or "",
            }
        if _GPU_PROBE_CACHE is None:
            _GPU_PROBE_CACHE = {
                "cuda": False,
                "gpu_name": _detect_adapter_name(),
                "vram_total_mb": 0,
                "vram_free_mb": 0,
                "torch_version": torch.__version__,
                "cuda_version": "",
            }
        return _GPU_PROBE_CACHE
    except Exception:  # noqa: BLE001
        if _GPU_PROBE_CACHE is None:
            _GPU_PROBE_CACHE = {
                "cuda": False,
                "gpu_name": _detect_adapter_name(),
                "vram_total_mb": 0,
                "vram_free_mb": 0,
                "torch_version": "",
                "cuda_version": "",
            }
        return _GPU_PROBE_CACHE


def available_models(vram_total_mb: int, cuda: bool) -> list[dict[str, Any]]:
    out = []
    for key, spec in MODEL_SPECS.items():
        fits = (not cuda) or (vram_total_mb >= spec["min_vram_mb"])
        out.append({
            "key": key,
            "label": spec["label"],
            "min_vram_mb": spec["min_vram_mb"],
            "supported": fits,
            "reason": "" if fits else f"Requires >= {spec['min_vram_mb']} MB VRAM (GPU has {vram_total_mb} MB)",
        })
    return out


def resolve_batch_and_accum(
    arch: str, img_size: int, requested_batch: int | str, amp: bool,
    free_vram_mb: int, cuda: bool,
) -> tuple[int, int]:
    """Compute (micro_batch_size, grad_accum_steps) that fits inside 85% of free VRAM."""
    spec = MODEL_SPECS[arch]
    scale = (img_size / 224.0) ** 2 * (1.0 if amp else 1.7)
    per_sample = max(2.0, spec["per_sample_mb"] * scale)

    if not cuda or free_vram_mb <= 0:
        b = 32 if requested_batch == "auto" else int(requested_batch)
        return b, 1

    budget_mb = max(256.0, free_vram_mb * 0.85 - spec["weights_mb"] - 350.0)
    max_fit = max(8, (int(budget_mb // per_sample) // 8) * 8)
    max_fit = min(max_fit, 256)

    if requested_batch == "auto":
        return max_fit, 1

    req = int(requested_batch)
    if req <= max_fit:
        return req, 1

    accum = math.ceil(req / max_fit)
    micro = max(8, req // accum)
    return micro, accum


class JobManager:
    """Single-GPU bounded FIFO queue backed by SQLite."""

    def __init__(
        self, db: Database, runner: Callable[[str], None] | None = None,
        max_queued_per_client: int = 2,
    ) -> None:
        self.db = db
        self.runner = runner
        self.max_queued_per_client = max_queued_per_client
        self._gpu_lock = threading.Lock()
        self._q: queue.PriorityQueue[tuple[int, float, str]] = queue.PriorityQueue()
        self._control_flags: dict[str, dict[str, bool]] = {}
        self._flag_lock = threading.Lock()
        self._stop = threading.Event()
        self._worker: threading.Thread | None = None
        self._restore_queued()

    def _restore_queued(self) -> None:
        for j in self.db.list_jobs():
            if j["state"] == JobState.QUEUED.value:
                self._q.put((-int(j["priority"]), float(j["queued_at"]), j["job_id"]))

    def start(self) -> None:
        if self._worker and self._worker.is_alive():
            return
        self._stop.clear()
        self._worker = threading.Thread(target=self._loop, name="gpu-job-dispatcher", daemon=True)
        self._worker.start()

    def stop(self) -> None:
        self._stop.set()
        self._q.put((999, 0.0, ""))

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                _, _, job_id = self._q.get(timeout=0.5)
            except queue.Empty:
                continue
            if not job_id or self._stop.is_set():
                continue
            row = self.db.get_job(job_id)
            if not row or row["state"] != JobState.QUEUED.value:
                continue
            with self._gpu_lock:
                if self.runner:
                    try:
                        self.runner(job_id)
                    except Exception as exc:  # noqa: BLE001
                        LOG.exception("job %s runner crashed", job_id)
                        self.db.update_job_state(job_id, JobState.FAILED.value, str(exc))

    def submit(self, cfg: JobConfig, client_id: str, priority: int = 0) -> dict[str, Any]:
        ds = self.db.get_dataset(cfg.dataset_id)
        if not ds or ds["state"] != "READY":
            raise ValueError("DATASET_NOT_READY")

        caps = probe_gpu()
        if cfg.device == "gpu" and caps["cuda"]:
            spec = MODEL_SPECS[cfg.model]
            if caps["vram_total_mb"] < spec["min_vram_mb"]:
                raise ValueError(
                    f"CONFIG_INVALID: {spec['label']} needs >= {spec['min_vram_mb']} MB VRAM, "
                    f"server has {caps['vram_total_mb']} MB"
                )

        # Enforce per-client cap
        active_for_client = [
            j for j in self.db.list_jobs()
            if j["submitted_by"] == client_id and j["state"] in (JobState.QUEUED.value, JobState.TRAINING.value)
        ]
        if len(active_for_client) >= self.max_queued_per_client:
            raise OverflowError("QUEUE_FULL")

        micro_batch, accum = resolve_batch_and_accum(
            cfg.model, cfg.img_size, cfg.batch_size, cfg.amp,
            caps["vram_free_mb"], caps["cuda"] and cfg.device == "gpu",
        )
        job_id = f"job-{uuid.uuid4().hex[:8]}"
        self.db.create_job(
            job_id=job_id,
            dataset_id=cfg.dataset_id,
            job_name=cfg.job_name,
            config_json=cfg.model_dump_json(),
            state=JobState.QUEUED.value,
            submitted_by=client_id,
            resolved_batch_size=micro_batch,
            grad_accum_steps=accum,
            priority=priority,
        )
        self._set_flags(job_id, pause=False, cancel=False)
        self._q.put((-priority, 0.0, job_id))
        return self.job_status(job_id)

    def _set_flags(self, job_id: str, pause: bool | None = None, cancel: bool | None = None) -> None:
        with self._flag_lock:
            f = self._control_flags.setdefault(job_id, {"pause": False, "cancel": False})
            if pause is not None:
                f["pause"] = pause
            if cancel is not None:
                f["cancel"] = cancel

    def flags(self, job_id: str) -> dict[str, bool]:
        with self._flag_lock:
            return dict(self._control_flags.get(job_id, {"pause": False, "cancel": False}))

    def pause(self, job_id: str) -> dict[str, Any]:
        j = self.db.get_job(job_id)
        if not j:
            raise KeyError(job_id)
        if not can_transition(JobState(j["state"]), JobState.PAUSED):
            raise RuntimeError(f"JOB_STATE: cannot pause job in state {j['state']}")
        self._set_flags(job_id, pause=True)
        return self.job_status(job_id)

    def resume(self, job_id: str) -> dict[str, Any]:
        j = self.db.get_job(job_id)
        if not j:
            raise KeyError(job_id)
        if j["state"] != JobState.PAUSED.value:
            raise RuntimeError(f"JOB_STATE: cannot resume job in state {j['state']}")
        self._set_flags(job_id, pause=False, cancel=False)
        self.db.update_job_state(job_id, JobState.QUEUED.value)
        self._q.put((-int(j["priority"]), float(j["queued_at"]), job_id))
        return self.job_status(job_id)

    def cancel(self, job_id: str) -> dict[str, Any]:
        j = self.db.get_job(job_id)
        if not j:
            raise KeyError(job_id)
        state = JobState(j["state"])
        if not can_transition(state, JobState.CANCELLED):
            raise RuntimeError(f"JOB_STATE: cannot cancel job in state {j['state']}")
        self._set_flags(job_id, cancel=True)
        if state in (JobState.QUEUED, JobState.PAUSED):
            self.db.update_job_state(job_id, JobState.CANCELLED.value)
        return self.job_status(job_id)

    def queue_position(self, job_id: str) -> int:
        queued = [j["job_id"] for j in self.db.list_jobs() if j["state"] == JobState.QUEUED.value]
        return queued.index(job_id) + 1 if job_id in queued else 0

    def job_status(self, job_id: str) -> dict[str, Any]:
        j = self.db.get_job(job_id)
        if not j:
            raise KeyError(job_id)
        j["config"] = json.loads(j.pop("config_json"))
        j["queue_position"] = self.queue_position(job_id)
        j["epochs"] = self.db.get_epochs(job_id)
        j["artifacts"] = self.db.get_artifacts(job_id)
        return j
