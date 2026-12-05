# Engineering Report: GPUshare — Distributed Image Dataset Training, Matching & Remote Compression

## 1. Executive Summary

**GPUshare** (`Image_Dataset_GPUshare/`) is a LAN-first distributed deep learning and media-processing system designed to offload **image dataset validation, CNN training, evaluation, PDF report generation, content-based image matching, and remote file/video compression** from a thin Client laptop onto a Server compute node over a direct Ethernet cable or shared Wi-Fi network without internet access.

| Subsystem / Property | Verified Implementation |
|---|---|
| **Transport & Security** | Self-signed TLS on HTTPS/WSS `TCP :7575` with SPKI fingerprint pinning + 6-digit one-time pairing → Bearer token auth + private-subnet guard |
| **LAN Discovery** | Zero-config UDP broadcast beacon on `UDP :37020` (`GPUSHARE_DISCOVER_V1` / `GPUSHARE_ANNOUNCE_V1`), prioritizing physical wired Ethernet over Wi-Fi and filtering virtual adapters |
| **Web UIs (Offline)** | Local FastAPI UI servers with pure local HTML/CSS/Canvas/SVG (zero external URLs): Server UI on `127.0.0.1:8444`, Client UI on `127.0.0.1:8445` |
| **Dataset Pipeline** | Client scans labeled/unlabeled `images/` folders, hashes files in parallel, and uploads 4 MB tar chunks over 4 streams; Server decodes (OpenCV/Pillow), checks dimensions, computes 64-bit `dHash`, caches 256px/128px JPEGs, and creates stratified `train/val/test` splits |
| **Training Engines** | PyTorch CUDA (AMP FP16 + `GradScaler`, `ResNet-18`, `MobileNetV3-Small`, `EfficientNet-B0`, `ResNet-50`, `ViT-Tiny/16` + TorchScript export) and automatic CPU fallback (`NumPyClassifier` over 512-d visual features) |
| **Queue & Concurrency** | SQLite WAL persistence (`db.py`) + single-GPU execution lock (`job_manager.py`) + VRAM-adaptive batching/grad-accumulation + Pause/Resume/Cancel |
| **Visualization** | Live HTML5 Canvas neuron graph (`web/netviz.js`) driven by server `telemetry.viz` (`cnn_pytorch` / `feature_classifier`), per-batch loss & per-epoch accuracy SVG charts |
| **Results & Matching** | Publishes final metrics (`accuracy`, `top5_accuracy`, `macro_f1`, `backend`) before marking job `completed`; saves `report.pdf`, `curves.png`, `confusion.png`, `history.csv`, `metrics.json`, `model.pt`/`model.ts`, `package.zip`; 4-tier query image matching (`exact`, `near_duplicate`, `same_class_strong`, `same_class_weak`) |
| **Compression Offload** | Discreet corner-button remote compression offload (`server/compress.py`: FFmpeg `libx264` CRF 28 or ZIP Deflate-9/LZMA + SHA-256) |
| **Packaging & Tests** | Portable Windows `.exe` suite (`Image_Dataset_GPUshare/dist/GPUshare/`: `GPUshare-Server.exe`, `GPUshare-Client.exe`); **27** automated tests in `Image_Dataset_GPUshare/tests/` |

---

## 2. End-to-End Image Training & Matching Workflow

1. **Network & Pairing:** Either connect an Ethernet cable directly (`tools/netsetup.py` configures `192.168.50.1/24` and `192.168.50.2/24` with `metric=500` so Wi-Fi/internet keeps working) or connect both PCs to the same Wi-Fi. Client discovers Server via UDP `:37020`, pins its TLS SPKI hash, and swaps the Server's 6-digit code for an authenticated Bearer token (`/v1/pair`).
2. **Dataset Upload (`client/transfer.py` → `server/storage.py` + `server/prep.py`):** Client builds a JSON manifest classifying labeled vs. unlabeled folders (`labeled` when ≥80% of files sit under class subfolders), groups entries into 4 MB tar batches, and uploads them concurrently with resume checkpoints and SHA-256 verification. Server prepares cached 256px images, 128px thumbnails, and 64-bit `dHash` fingerprints.
3. **Server-Side CNN Training (`server/job_manager.py` → `server/trainer/worker.py`):** The job runs exclusively on the Server (`0%` Client compute load). When PyTorch + CUDA/CPU are available (`GPUshareNet` wrapping `torchvision` backbones + 512-d embedding head), mixed-precision training runs and exports both `model.pt` and TorchScript `model.ts`. Without PyTorch (e.g., inside the compact portable `.exe`), training runs via `NumpyClassifier` over 512-d normalized features and exports `model.pt` (`npz` weights) so every artifact, metric, and matching workflow still succeeds identically.
4. **Live Telemetry & Neuron Graph (`server/trainer/telemetry.py` + `web/netviz.js`):** Throttled at 4 Hz (`tw.should_publish()`), snapshots write atomically with a Windows `PermissionError` retry guard to `telemetry.json`. Each frame includes `viz` containing 12 normalized feature-group activations (`feature_acts`), weight strengths (`links`), and class softmax probabilities (`probs`).
5. **Results & Report Integrity (`6. Results & Report`):** Before transitioning a job's DB state to `completed`, `worker.py` writes the final `metrics` and `tw.sticky["viz"]` snapshot to `telemetry.json`; `GET /v1/jobs/{job_id}` also falls back to `artifacts/metrics.json`. Client route ordering ensures `POST /local/job/{job_id}/download`, `GET /local/job/{job_id}/file/{kind}`, `POST /local/job/{id}/open-pdf`, and `POST /local/job/{job_id}/open` match cleanly before `{action}` (`pause`/`resume`/`cancel`).
6. **Query Image Matching (`server/retrieval/index.py`):** Completed jobs persist normalized embeddings in `embeddings.npy` (and `faiss.index` when `faiss-cpu` is installed). Uploading a query image on tab 7 classifies it and retrieves matching dataset images tiered into `exact` (SHA-256), `near_duplicate` (dHash Hamming ≤ 6), `same_class_strong`, and `same_class_weak`.

---

## 3. Discreet Corner Compression Offload

- **Discreet Corner Compression (`server/compress.py`):** Both Client (`web/client.html`) and Server (`web/server.html`) expose a low-opacity bottom-right corner trigger (`.corner-trigger`) opening a modal UI. Files sent via `/local/compress` → `/v1/compress/run` are transcoded with `ffmpeg` (`libx264`, CRF 28, `-pix_fmt yuv420p`, `aac -strict -2` with `libvo_aacenc` fallback) for video inputs when FFmpeg is installed, or compressed with `zipfile` (`ZIP_DEFLATED` level 9 or `ZIP_LZMA`), streamed back to `results/compressed/`, and SHA-256 verified.

---

## 4. Verification Summary

| Command | Scope | Details |
|---|---|---|
| `cd Image_Dataset_GPUshare; python -m pytest tests -v -p no:cacheprovider` | Full GPUshare Suite (27 tests) | `test_netsetup.py`, `test_phase1.py`, `test_phase2.py`, `test_phase3_4.py`, `test_phase5_gui.py`, `test_schemas.py`, `test_web_ui.py` |
| `python tools/build_exe.py` (`Image_Dataset_GPUshare/`) | Portable Windows Build | Produces `GPUshare-Server.exe` & `GPUshare-Client.exe` inside `Image_Dataset_GPUshare/dist/GPUshare/` |
