"""GPU stats sampler (NVML / PyTorch) and 4 Hz telemetry snapshot publisher."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

try:
    import pynvml  # type: ignore
    pynvml.nvmlInit()
    _NVML_OK = True
except Exception:  # noqa: BLE001
    _NVML_OK = False


def sample_gpu_stats() -> dict[str, Any]:
    """Return {gpu_util_pct, vram_used_mb, vram_total_mb, temp_c, power_w}."""
    if _NVML_OK:
        try:
            h = pynvml.nvmlDeviceGetHandleByIndex(0)
            util = pynvml.nvmlDeviceGetUtilizationRates(h)
            mem = pynvml.nvmlDeviceGetMemoryInfo(h)
            temp = pynvml.nvmlDeviceGetTemperature(h, pynvml.NVML_TEMPERATURE_GPU)
            try:
                power = round(pynvml.nvmlDeviceGetPowerUsage(h) / 1000.0, 1)
            except Exception:  # noqa: BLE001
                power = 0.0
            return {
                "gpu_util_pct": int(util.gpu),
                "vram_used_mb": int(mem.used // (1024 * 1024)),
                "vram_total_mb": int(mem.total // (1024 * 1024)),
                "temp_c": int(temp),
                "power_w": power,
            }
        except Exception:  # noqa: BLE001
            pass

    try:
        import torch  # type: ignore
        if torch.cuda.is_available():
            free_b, total_b = torch.cuda.mem_get_info(0)
            return {
                "gpu_util_pct": 0,
                "vram_used_mb": int((total_b - free_b) // (1024 * 1024)),
                "vram_total_mb": int(total_b // (1024 * 1024)),
                "temp_c": 0,
                "power_w": 0.0,
            }
    except Exception:  # noqa: BLE001
        pass

    return {"gpu_util_pct": 0, "vram_used_mb": 0, "vram_total_mb": 0, "temp_c": 0, "power_w": 0.0}


class TelemetryWriter:
    """Writes atomic JSON snapshots for cross-process / 4 Hz WebSocket consumption."""

    def __init__(self, job_dir: Path) -> None:
        self.snap_path = job_dir / "telemetry.json"
        self.log_path = job_dir / "logs" / "train.log"
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        self._last_write = 0.0
        self.sticky: dict[str, Any] = {}  # fields merged into every published snapshot

    def log(self, level: str, line: str) -> None:
        ts = time.strftime("%H:%M:%S")
        with self.log_path.open("a", encoding="utf-8") as f:
            f.write(f"[{ts}] {level.upper():5s} {line}\n")

    def should_publish(self) -> bool:
        return (time.monotonic() - self._last_write) >= 0.25

    def publish(self, payload: dict[str, Any], force: bool = False) -> None:
        now = time.monotonic()
        if not force and (now - self._last_write) < 0.25:  # <= 4 Hz
            return
        self._last_write = now
        data = {**self.sticky, **payload, "gpu": sample_gpu_stats(), "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())}
        raw = json.dumps(data)
        tmp = self.snap_path.with_suffix(".tmp")
        tmp.write_text(raw, encoding="utf-8")
        for _ in range(5):
            try:
                tmp.replace(self.snap_path)
                return
            except PermissionError:
                time.sleep(0.01)
        try:
            self.snap_path.write_text(raw, encoding="utf-8")
        except PermissionError:
            pass
