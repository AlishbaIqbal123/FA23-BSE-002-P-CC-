# Product Requirements Document (PRD) — GPUshare

## 1. Problem Statement

Training convolutional neural networks (CNNs), indexing image embeddings, generating evaluation reports, and running content-based image similarity search over a multi-class image dataset overload a thin laptop's CPU/thermals and often fail without a desktop GPU. **GPUshare** (`gpushare/`) solves this over a plain local network (direct Ethernet cable or shared Wi-Fi, with no internet required) by keeping dataset scanning and UI control lightweight on the Client while executing **100% of dataset preparation, CNN training, indexing, evaluation, query matching, and optional remote compression on the Server**.

---

## 2. Primary Goals

| # | Goal | Verification |
|---|---|---|
| **G1** | Zero-config Ethernet-first + Wi-Fi LAN discovery & SPKI-pinned pairing | `test_phase1.py`, `test_netsetup.py`, `test_phase2.py` |
| **G2** | Resumable, SHA-256 verified dataset upload for labeled (`class/*.jpg`) & unlabeled (`*.jpg`) folders | `test_phase2.py`, `test_schemas.py` |
| **G3** | 100% server-side CNN training with persistent SQLite FIFO queue & single-GPU lock | `test_phase3_4.py`, `test_phase5_gui.py` |
| **G4** | Live neuron-graph visualization + per-batch/epoch loss & accuracy telemetry (4 Hz + WSS) | `test_phase3_4.py`, `test_web_ui.py` |
| **G5** | Reliable **Results & Report** (`accuracy`, `top5_accuracy`, `macro_f1`, `backend`, `model.pt`/`model.ts`, `report.pdf`, `curves.png`, `confusion.png`, `package.zip`) | `test_phase3_4.py`, `test_web_ui.py` |
| **G6** | 4-tier content-based **Query Image Matching** (`exact`, `near_duplicate`, `same_class_strong`, `same_class_weak`) + CPU-vs-GPU probe | `test_phase3_4.py` |
| **G7** | Graceful CPU fallback when CUDA/PyTorch are absent (`opencv`/`Pillow` + `512-d` NumPy feature classifier) | Portable `.exe` smoke tests & `pytest` |
| **G8** | Discreet corner-button **Remote File/Video Compression Offload** (`FFmpeg` H.264 + `ZIP` + SHA-256) & standalone **LANShare** | `test_web_ui.py`, `test_lanshare.py` |

---

## 3. Users & Workflows

| User | Workflow |
|---|---|
| **Dataset Owner (Client Laptop)** | Pairs with Server via 6-digit code, scans `images/`, uploads chunks, configures CNN architecture/epochs/batch, watches live neuron graph, inspects Results & downloads PDF/model, matches query images, or uses the corner gear modal to compress a file/video remotely |
| **Compute Node Operator (Server PC)** | Launches Server Dashboard (`:8444`), shares Pairing Code, monitors incoming dataset ring, active job queue, CNN pipeline stages, neuron graph, stored artifacts, and incoming compression tasks |

---

## 4. Functional Requirements

### FR1 Networking, Discovery & Security (`netsetup.py`, `discovery.py`, `security.py`)
- Wired Ethernet static link `192.168.50.1/24` (Server) ↔ `192.168.50.2/24` (Client) with `gateway=none` and `metric=500` so Wi-Fi/internet remains unaffected; automatic fallback discovery on any shared Wi-Fi / LAN subnet (`10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`, `169.254.0.0/16`).
- UDP beacon on port `37020`; self-signed HTTPS/WSS on port `7575` with SPKI SHA-256 pinning, 6-digit pairing code exchange (`POST /v1/pair`) -> Bearer token auth, pairing failure lockout, and LAN subnet guard.

### FR2 Dataset Manifest, Upload & Server Preparation (`transfer.py`, `storage.py`, `prep.py`)
- Classifies datasets automatically as `labeled` (≥80% in class subfolders) or `unlabeled` (flat folder).
- Uploads `4 MiB` tar chunks across `4` parallel streams with per-chunk resume and SHA-256 validation.
- Server validates decoding and dimensions (`MAX_PIXELS = 100,000,000`), applies EXIF transpose, computes 64-bit `dHash`, saves 256px prepared + 128px thumbnail JPEGs, and creates stratified `train`/`val`/`test` splits.

### FR3 CNN Configuration & Server Execution (`job_manager.py`, `trainer/worker.py`, `models.py`)
- Supported architectures: `mobilenet_v3_s`, `resnet18`, `efficientnet_b0`, `resnet50`, `vit_tiny`.
- Adaptive VRAM batching (`4 GB` / `8 GB` aware) and gradient accumulation; persisted SQLite WAL job queue with single-GPU execution lock and `pause` / `resume` / `cancel` state transitions.
- Executes via PyTorch (`cuda` AMP FP16 or `cpu`, exporting `model.pt` + TorchScript `model.ts`) when installed, or 512-d NumPy fallback (`model.pt` weights archive) when PyTorch is excluded.

### FR4 Live Monitoring & Neuron Graph (`telemetry.py`, `web/netviz.js`)
- Throttled 4 Hz (`telemetry.json`) + WebSocket `/v1/jobs/{job_id}/events` updates carrying epoch, step, `images_trained`, `loss`, `val_acc`, `throughput_img_s`, `eta_s`, GPU/VRAM stats, and `viz` (`feature_acts`, `links`, `probs`, `classes`, `mode`).
- Client page 5 and Server Live Monitor render an animated HTML5 canvas neuron graph alongside per-batch loss and per-epoch validation accuracy SVG charts.

### FR5 Results, Model Download & PDF Report (`6. Results & Report`)
- Final `metrics` (`accuracy`, `top5_accuracy`, `macro_f1`, `backend`) and `tw.sticky["viz"]` are written to `telemetry.json` **before** updating the job DB state to `completed`, with fallback to `artifacts/metrics.json`.
- Client provides a completed-job selector dropdown (surviving page reloads), metric meters, **Download Model & PDF Report** (`POST /local/job/{id}/download`), **Open PDF Report** (`POST /local/job/{id}/open-pdf`), **Open Results Folder** (`POST /local/job/{id}/open`), direct links (`report.pdf`, `model.pt`/`model.ts`, `package.zip`), and `curves.png` / `confusion.png` previews.

### FR6 Content-Based Query Image Matching & Benchmark (`retrieval/index.py`, `benchmark.py`)
- Indexes normalized 512-d embeddings in `embeddings.npy` (and `faiss.index` when `faiss-cpu` is available).
- Evaluates a query image via `POST /v1/test` and categorizes dataset matches into 4 tiers: `exact`, `near_duplicate`, `same_class_strong`, `same_class_weak`, returning prediction, counts, latency, and thumbnails.
- Supports bounded CPU-vs-GPU benchmark probes (`POST /v1/experiments`, max `2000` images × `2` epochs).

### FR7 Discreet Corner Compression Offload & LANShare (`server/compress.py`, `lanshare/`)
- Both Client (`:8445`) and Server (`:8444`) Web UIs expose a subtle bottom-right `.corner-trigger` button opening an isolated compression modal (`POST /local/compress` → `POST /v1/compress/run` → `GET /v1/compress/{task_id}/download` → SHA-256 verification).
- Compresses video with `ffmpeg` (`libx264` CRF 28, `-pix_fmt yuv420p`, `aac -strict -2` / `libvo_aacenc` fallback) when available, and falls back cleanly to `zipfile` (`ZIP_DEFLATED` level 9 or `ZIP_LZMA`) for arbitrary files.
- `lanshare/` provides direct peer-to-peer file/folder transfer over TCP `:9443` and UDP `:37021` (`Web UI :8446`).

---

## 5. Non-Functional Requirements

| # | Requirement | Implementation |
|---|---|---|
| **N1** | Zero internet dependency | 100% offline HTML/CSS/JS assets (`test_offline_html_css_assets_have_no_external_urls` enforces zero `http://`/`https://`/`cdn`) |
| **N2** | Zero client compute load | Client runs only UI + chunk streaming; all decoding, training, indexing, PDF generation & compression run on Server |
| **N3** | Path & auth safety | `ManifestEntry` rejects traversal/absolute/drive paths; `safe_id()` sanitizes IDs; private-subnet middleware blocks WAN clients |
| **N4** | Portable deployment | Self-contained Windows `.exe` suite via `gpushare/tools/build_exe.py` (`GPUshare-NetSetup.exe`, `GPUshare-Server.exe`, `GPUshare-Client.exe`, `GPUshare-LANShare.exe`) |

---

## 6. Acceptance Criteria

1. `cd gpushare; python -m pytest tests -v -p no:cacheprovider` passes (**29 passed**).
2. `python -m pytest tests -q -p no:cacheprovider` (legacy root RDO video/compute suite) passes (**199 passed**).
3. Rebuilt `GPUshare-Server.exe` + `GPUshare-Client.exe` complete pairing, dataset upload, training, Results & PDF/model download (`telemetry.metrics` + `telemetry.viz`), and compression offload end-to-end.
