# Testing & Verification

The repository contains two automated `pytest` suites (**228 tests total**, all passing).

---

## 1. GPUshare Test Suite (`gpushare/tests/` — **29 passed**)

```powershell
cd gpushare
python -m pytest tests -v -p no:cacheprovider
```

Runs against both **PyTorch + OpenCV** (`torch 2.15.0+cpu`, `torchvision 0.29.2+cpu`, `opencv-python 5.1.0`) when installed AND the portable CPU fallback (`NumPyClassifier` + `Pillow` + `ZIP`) when PyTorch is excluded.

| File | Tests | What It Verifies |
|---|---|---|
| `gpushare/tests/test_lanshare.py` | 2 | LANShare UDP peer discovery, TCP folder & ZIP transfer, offline Web UI endpoints (`8446`) |
| `gpushare/tests/test_netsetup.py` | 2 | Wired Ethernet priority, Wi-Fi fallback routing (`netinfo`), and firewall command dry-run (`7575`, `37020`, `9443`, `37021`) |
| `gpushare/tests/test_phase1.py` | 3 | Loopback UDP discovery (`37020`), subnet/IP validation, SPKI TLS cert pinning & pairing |
| `gpushare/tests/test_phase2.py` | 4 | Pairing brute-force lockout, 4 MB resumable chunk upload & SHA-256 tamper rejection, FIFO queue, 4 GB / 8 GB adaptive batching |
| `gpushare/tests/test_phase3_4.py` | 2 | E2E labeled + unlabeled image dataset upload, ResNet-18 training, `telemetry.viz` + final `metrics`, `report.pdf` + `model.pt` artifacts, 4-tier query image matching, and CPU-vs-GPU benchmark probe |
| `gpushare/tests/test_phase5_gui.py` | 2 | Headless PySide6 Server/Client window instantiation and live background `QThread` training against Server |
| `gpushare/tests/test_schemas.py` | 9 | `JobState` transition matrix, path traversal / absolute path rejection (`ManifestEntry`), labeled vs. unlabeled auto-detection |
| `gpushare/tests/test_web_ui.py` | 5 | Zero external URL check on HTML/CSS/JS, Server & Client UI `/local/*` endpoints, `netviz.js` serving & UI DOM hooks, Results & PDF/model download (`model.pt`), `/local/jobs`, and E2E Remote Compression Offload with SHA-256 verification |

### Portable Executable End-to-End Verification
Built via `python tools/build_exe.py` (excluding `torch`/`torchvision` from `GPUshare-Server.exe` for compact distribution):
- Launched both `GPUshare-Server.exe --no-browser` (`:18444` / API `:17575`) and `GPUshare-Client.exe --no-browser` (`:18445`).
- Verified `/static/netviz.js`, `/local/pair`, `/local/scan`, `/local/upload`, `/local/submit`, live `telemetry.viz`, final `telemetry.metrics`, `/local/job/{id}/download`, `/local/job/{id}/file/{report,curves,confusion,model,package}`, and `/local/jobs` all returned HTTP `200`.

---

## 2. Legacy Root Test Suite (`tests/` — **199 passed**)

```powershell
pip install -r requirements.txt -r requirements-dev.txt
python -m pytest tests -q -p no:cacheprovider
```

Covers the original PyQt6 TCP-framed video transcoding and compute daemon:

| File | Tests | Focus |
|---|---|---|
| `tests/test_protocol.py` | 20 | Length-prefixed binary framing, oversized payload guards, truncated reads, socket pairs |
| `tests/test_messages.py` | 49 | `JobSpec` / `Capabilities` validation, filename sanitisation, JSON round-trips |
| `tests/test_checksum.py` | 18 | Streaming SHA-256, empty/large inputs, `.part` atomic promotion |
| `tests/test_ffmpeg_engine.py` | 39 | Command building, encoder fallback, scaling arithmetic, progress parsing, 2013 FFmpeg quirks |
| `tests/test_capabilities.py` | 17 | Encoder allow-list, ffprobe/GPU/PyTorch probing, legend filtering |
| `tests/test_job_queue.py` | 12 | FIFO order, bounded concurrency, cancellation races, pool shutdown |
| `tests/test_e2e.py` | 24 | Real TCP daemon, handshake, upload, FFmpeg transcode, `TorchComputeEngine`, progress monotonicity, error paths |
| `tests/test_gui.py` | 9 | Headless PyQt6 GUI timer responsiveness & queued `QThread` dispatch |
| `tests/test_watcher.py` | 6 | Automated Downloads folder stabilization & auto-offload signaling |
| `tests/test_folder_render.py` | 5 | Batch folder video render queueing & execution |
