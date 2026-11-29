# GPUshare — Distributed Image Dataset Training & Matching Over LAN

**GPUshare** (`gpushare/`) lets a lightweight Client laptop offload **image dataset validation, CNN training, model evaluation, PDF report generation, and content-based query image matching** to a stronger Server PC over a direct Ethernet cable or shared Wi-Fi network — with **0% training load on the Client** and **no internet required**.

It also includes **LANShare** (direct peer-to-peer file/folder transfer) and a discreet corner-button **Remote File / Video Compression Offload** utility (`FFmpeg` H.264 + `ZIP` with SHA-256 verification).

```text
  CLIENT LAPTOP (Dataset Owner)                        SERVER PC (GPU / Compute Node)
  +-------------------------------------+              +-------------------------------------+
  | Offline Web UI (127.0.0.1:8445)     |              | Offline Web UI (127.0.0.1:8444)     |
  | 1. Connect & Pair (UDP 37020)       |  HTTPS :7575 | 1. Dashboard (IP, Code, RX, Train)  |
  | 2. Select images/ Dataset & Scan    |  SPKI-pinned | 2. Job Queue (Single-GPU Lock)      |
  | 3. Configure CNN (ResNet/MobileNet) | ===========> | 3. Live Monitor (CNN Neuron Graph)  |
  | 4. Chunked Upload (4 MB x 4 streams)|              | 4. Artifacts (Models, PDFs, Charts) |
  | 5. Live Monitor (Neuron Graph + SVG)| <=========== |                                     |
  | 6. Results & PDF Report + model.pt  |  4 Hz JSON   | PyTorch CUDA/AMP or NumPy 512-d     |
  | 7. Query Image Match & Benchmark    |  + WSS       | + FAISS/Cosine Index + PDF Report   |
  +-------------------------------------+              +-------------------------------------+
        └─ Bottom-right gear icon: Discreet Remote File / Video Compression Offload ─┘
```

---

## Key Capabilities

1. **Direct Ethernet Cable + Same Wi-Fi Support (`tools/netsetup.py`)**
   - Configures wired Ethernet interfaces to `192.168.50.1/24` (Server) and `192.168.50.2/24` (Client) with `gateway=none` and interface `metric=500` so Wi-Fi/internet keeps working uninterrupted.
   - Creates Windows Firewall rules for TCP `7575`, UDP `37020`, LANShare (`9443`/`37021`), and ICMPv4 echo.
   - When no Ethernet cable is plugged in, automatically discovers and pairs over any shared Wi-Fi or LAN subnet (`10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`, `169.254.0.0/16`).
2. **Dataset Scanning, Validation & Resumable Chunked Transfer**
   - Supports both **labeled** folders (`images/<class_name>/*.jpg`) and **unlabeled** flat image folders (`images/*.jpg`).
   - Validates image decoding and dimensions (`MAX_PIXELS = 100M`), computes EXIF-corrected `256px`/`128px` cached JPEGs + 64-bit `dHash`, deduplicates content-addressed images, and uploads 4 MB tar chunks across 4 parallel streams with resume and SHA-256 verification.
3. **100% Server-Side CNN Training (`resnet18`, `mobilenet_v3_s`, `efficientnet_b0`, `resnet50`, `vit_tiny`)**
   - Uses PyTorch (`cuda` with AMP FP16 + `GradScaler` when available, or PyTorch CPU) and cleanly falls back to a 512-d visual feature extractor + NumPy classifier when PyTorch is absent (such as inside compact portable `.exe` builds).
   - Memory-adaptive batching calibrates batch size and gradient accumulation for 4 GB / 8 GB GPUs under a persistent SQLite WAL FIFO job queue and single-GPU execution lock.
4. **Live Neuron-Graph Monitor (`web/netviz.js`)**
   - Real-time animated HTML5 canvas on both Client page 5 and Server Live Monitor: image input → 12 normalized feature groups (brightness = activation) → class output neurons (size = softmax probability), with link thickness = learned weight magnitude and animated data-flow dots.
   - Paired with live per-batch loss and per-epoch validation accuracy SVG charts, GPU/VRAM utilization, throughput (`img/s`), and ETA.
5. **Results, Metrics, Charts & PDF Report (`6. Results & Report`)**
   - Displays **Test Accuracy**, **Top-5 Accuracy**, **Macro F1**, and **Backend** (with job switcher dropdown surviving reloads).
   - Downloads `model.pt` (and `model.ts` in PyTorch mode), `report.pdf`, `curves.png`, `confusion.png`, `history.csv`, `metrics.json`, and `package.zip` directly to `results/<job_id>/`, with **Open PDF Report** and **Open Results Folder** buttons.
6. **Content-Based Query Image Matching (`7. Query Image Match`)**
   - Answers *"how many"* and *"which"* images match a query image across 4 tiers: `exact` (SHA-256), `near_duplicate` (64-bit dHash Hamming ≤ 6), `same_class_strong` (cosine ≥ `tau_high`), and `same_class_weak` (cosine ≥ `tau_low`), using FAISS `IndexFlatIP` or PyTorch/NumPy exact dot product.
   - Also runs bounded CPU-vs-GPU comparison probes (`benchmark.py`).
7. **LANShare & Discreet Remote Compression Offload**
   - **LANShare (`lanshare/`):** Standalone P2P file/folder transfer app (`http://127.0.0.1:8446`, TCP `:9443`, UDP `:37021`).
   - **Discreet Corner Tool:** Subtle bottom-right gear button on both Client and Server Web UIs opens a modal to send any file or video to `/v1/compress/run`, compress on the Server (`ffmpeg` `libx264` CRF 28 with `aac`/`libvo_aacenc` or `zipfile` Deflate-9/LZMA), download back to `results/compressed/` with SHA-256 verification, and monitor tasks on the Server.

---

## Quick Start

### Option A: Portable Windows Executables (`gpushare/dist/GPUshare/`) — No Python Needed
Copy `gpushare/dist/GPUshare/` (or extract `GPUshare-portable.zip`) to both PCs:
1. *(Optional Ethernet cable setup, Administrator)* Run `1-Setup-Network-SERVER.bat` on the Server PC and `1-Setup-Network-CLIENT.bat` on the Client PC.
2. On the **Server PC**: double-click `2-Start-Server.bat` (opens `http://127.0.0.1:8444` showing LAN IP and 6-digit Pairing Code).
3. On the **Client PC**: double-click `3-Start-Client.bat` (opens `http://127.0.0.1:8445` to discover Server, enter Pairing Code, select `images/` dataset, train CNN, monitor live neuron graph, download PDF report & model, and match query images).
4. Optional (LANShare direct file/folder/video transfer): double-click `4-LANShare-Server.bat` on the Receiver PC (`:8446`) and `5-LANShare-Client.bat` on the Sender PC (`:8447`) — both launch the shared `GPUshare-LANShare.exe` with `--role server` / `--role client`.

### Option B: Run from Python Source
```powershell
cd gpushare
python server/web_app.py      # Server Web UI (http://127.0.0.1:8444) + HTTPS API (:7575)
python client/web_app.py      # Client Web UI (http://127.0.0.1:8445)
python lanshare/web_app.py    # LANShare Web UI (http://127.0.0.1:8446)
```

---

## Verification & Documentation Index

- **GPUshare Tests:** `cd gpushare; python -m pytest tests -v -p no:cacheprovider` — **29 passed**
- **Legacy TCP Video/Compute Prototype Tests:** `python -m pytest tests -q -p no:cacheprovider` — **199 passed**

| Document | Scope |
|---|---|
| [`DESKTOP_USER_GUIDE.md`](DESKTOP_USER_GUIDE.md) | Step-by-step non-technical guide for Client & Server UIs, Ethernet/Wi-Fi setup, Results, Matching, LANShare, and Compression |
| [`REPORT.md`](REPORT.md) | Engineering report covering architecture decisions, dataset training/matching pipeline, compression, and verified test results |
| [`docs/PRD.md`](docs/PRD.md) | Functional & non-functional requirements and acceptance criteria |
| [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) | Complete module map, concurrency model, training pipeline, neuron graph, and storage layout |
| [`docs/PROTOCOL.md`](docs/PROTOCOL.md) | GPUshare HTTPS/WSS REST endpoints (`:7575`), telemetry `viz` schema, UDP beacons (`:37020`), LANShare binary framing (`:9443`), and legacy TCP framing |
| [`docs/NETWORK.md`](docs/NETWORK.md) | Direct Ethernet (`192.168.50.x`) + Wi-Fi setup, port matrix, firewall rules, and troubleshooting |
| [`docs/TESTING.md`](docs/TESTING.md) | Complete breakdown of all **29** GPUshare tests + **199** legacy root tests |
| [`gpushare/README.md`](gpushare/README.md) | Quick developer reference inside `gpushare/` |

> *Note:* The repository root (`client/`, `server/`, `common/`, `desktop_hub.py`) preserves the earlier Phase-1 PyQt6 raw-TCP remote transcoding/compute application (`screenrecordigs/`, `screenshots/`, `benchmarks/RESULTS.md`) alongside the complete **GPUshare** system in `gpushare/`.
