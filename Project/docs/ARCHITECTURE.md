# System Architecture — GPUshare & LANShare

## 1. High-Level Topology (`gpushare/`)

**GPUshare** uses a clean split between local offline browser UI servers on each machine and an authenticated TLS API between machines:

```text
  CLIENT LAPTOP                                           SERVER PC (GPU / Compute Node)
  +---------------------------------------+               +---------------------------------------+
  | Browser UI (http://127.0.0.1:8445)    |               | Browser UI (http://127.0.0.1:8444)    |
  |   web/client.html + styles.css        |               |   web/server.html + styles.css        |
  |   web/netviz.js (Neuron Canvas + SVG) |               |   web/netviz.js (Neuron Canvas + SVG) |
  |   client/web_app.py (/local/*)        |  HTTPS :7575  |   server/web_app.py (/local/status)   |
  |     -> httpx (SPKI-pinned + Bearer)   | ============> |   server/api.py (/v1/* + WSS)         |
  |   client/transfer.py (4 MB x 4 strm)  |  UDP :37020   |   server/runtime.py + job_manager.py  |
  |                                       | <===========> |   server/prep.py (OpenCV / Pillow)    |
  | Local Results: results/<job_id>/      |               |   server/trainer/ (PyTorch or NumPy)  |
  | Compressed Out: results/compressed/   |               |   server/retrieval/ (FAISS / NumPy)   |
  +---------------------------------------+               |   server/compress.py (FFmpeg / ZIP)   |
                                                          |   server/db.py (SQLite WAL)           |
  LANSHARE (P2P File & Folder Transfer)                   +---------------------------------------+
    Client UI (:8447, --role client) <---- Binary TCP :9443 + UDP :37021 ----> Server UI (:8446, --role server)
```

---

## 2. Module Map (`gpushare/`)

| Module | Responsibility |
|---|---|
| `gpushare/shared/constants.py` | Ports (`API_PORT=7575`, `DISCOVERY_PORT=37020`), cable IPs (`192.168.50.1`/`192.168.50.2`), chunk size (`4 MiB`), allowed LAN subnets |
| `gpushare/shared/schemas.py` | Pydantic models (`Manifest`, `ManifestEntry`, `JobConfig`, `JobState` state machine, `PairRequest`/`PairResponse`, `ServerAnnouncement`, `TransferPlan`) |
| `gpushare/shared/security.py` | Self-signed TLS cert generator, SPKI SHA-256 pin verification, 6-digit pairing code, Bearer tokens, subnet guard |
| `gpushare/shared/discovery.py`, `netinfo.py` | UDP broadcast discovery (`:37020`), physical vs. virtual adapter classification, Ethernet/Wi-Fi peer IP selection |
| `gpushare/client/transfer.py` | Parallel dataset scanning/hashing (`Manifest`), resumable 4 MB tar batch streaming (`4` threads) |
| `gpushare/client/web_app.py` | Local Client UI server (`127.0.0.1:8445`) exposing `/local/*` routes (pairing, scan, upload, job submit/poll/control, `/local/jobs`, `/local/job/{id}/download`, `/local/job/{id}/file/{kind}`, `/local/job/{id}/open-pdf`, `/local/job/{id}/open`, `/local/match`, `/local/benchmark`, `/local/compress*`) |
| `gpushare/client/app.py`, `worker.py` | Optional PySide6 desktop GUI (`QThread` worker) sharing the same REST backend |
| `gpushare/server/api.py`, `runtime.py` | FastAPI HTTPS/WSS gateway (`:7575`), pairing lockout, dataset upload staging, job/artifact endpoints, `/v1/test`, `/v1/experiments`, `/v1/compress/run`, `/v1/compress/{task_id}/download` |
| `gpushare/server/db.py`, `storage.py` | SQLite WAL DB (`datasets`, `images`, `upload_batches`, `jobs`, `epochs`, `artifacts`, `experiments`) + atomic `.part` tar extraction |
| `gpushare/server/prep.py` | Parallel image decode (`cv2`/Pillow), EXIF transpose, 64-bit `dHash`, 256px/128px JPEG cache, stratified `train`/`val`/`test` splits |
| `gpushare/server/job_manager.py` | GPU capability probe (`nvidia-smi` / CUDA / CIM), 4 GB / 8 GB adaptive batching + grad accumulation, persisted FIFO queue + single-GPU lock |
| `gpushare/server/trainer/models.py` | `GPUshareNet` (`mobilenet_v3_s`, `resnet18`, `efficientnet_b0`, `resnet50`, `vit_tiny` with 512-d projection) + `NumpyClassifier` fallback |
| `gpushare/server/trainer/worker.py` | PyTorch AMP/CPU training loop + NumPy CPU training loop, `curves.png` / `confusion.png` / `report.pdf` + `package.zip` builder, `_make_viz` / `_make_torch_viz`, writes final `metrics` & `sticky["viz"]` before `COMPLETED` |
| `gpushare/server/trainer/telemetry.py` | NVML/Torch GPU stats sampler + 4 Hz throttled `telemetry.json` writer (`should_publish()`, Windows `PermissionError` retry guard) |
| `gpushare/server/retrieval/index.py` | Saves normalized `embeddings.npy` + `id_map.json` + optional `faiss.index`; 4-tier query matcher (`exact`, `near_duplicate`, `same_class_strong`, `same_class_weak`) |
| `gpushare/server/compress.py` | Server-side file/video compressor (`ffmpeg` `libx264` CRF 28 `-pix_fmt yuv420p` with `aac -strict -2` / `libvo_aacenc`, or `zipfile` Deflate-9 / LZMA fallback) + SHA-256 |
| `gpushare/server/web_app.py`, `app.py` | Local Server UI (`127.0.0.1:8444`) hosting `ServerHost`, GPU metrics, incoming transfer ring, job queue, CNN monitor, artifacts, and compression log; optional PySide6 UI |
| `gpushare/web/*` | Strictly offline UI assets: `client.html`, `server.html`, `lanshare.html`, `styles.css`, `netviz.js` |
| `gpushare/lanshare/*` | Shared P2P file/folder/video transfer (`--role server` `:8446` Receive Mode, `--role client` `:8447` Send Mode, `TCP :9443`, `UDP :37021`) |
| `gpushare/tools/*` | `netsetup.py` (Ethernet/Wi-Fi IP & firewall setup), `make_fixture.py`, `build_exe.py` (PyInstaller bundler) |

---

## 3. Key Runtime Pipelines

### 3.1 Dataset Transfer & Preparation
1. Client `POST /local/scan` inspects `images/` without copying files and detects `labeled` vs `unlabeled` mode.
2. Client `POST /local/upload` launches a background thread calling `upload_dataset()`, packing valid images into `4 MiB` uncompressed tar streams uploaded via 4 workers.
3. Server `storage.py` checks SHA-256 digests per entry and marks upload state/progress in `app.state.upload_state` (mirrored on Server Dashboard's `rx-ring` progress ring and Client's `4. Transfer` page).
4. Finalize runs `prep.prepare_dataset()`, writing `256px` prepared JPEGs and `128px` thumbnails into `datasets/<id>/`.

### 3.2 Training, Neuron Graph & Results Handoff
1. `JobManager` pops one queued job under a single-GPU lock.
2. `worker.py` trains via `_run_torch_training` (PyTorch CUDA/CPU) or `_run_numpy_training` (512-d NumPy fallback).
3. During training, `_make_torch_viz` / `_make_viz` compute 12 normalized feature-group activations, weight strengths (`links`), and class softmax probabilities (`probs`), published at 4 Hz to `telemetry.json`. Both UIs poll and pass `tel` to `NetViz.update()` (`web/netviz.js`).
4. On completion, `worker.py` indexes embeddings (`save_index`), builds `curves.png`, `confusion.png`, `report.pdf`, `history.csv`, `metrics.json`, `model.pt` (+ `model.ts`), and `package.zip`, writes final `metrics` + `sticky["viz"]` to `telemetry.json`, and **then** sets DB job state to `completed`.
5. Client route registration in `client/web_app.py` places `/download`, `/file/{kind}`, `/open-pdf`, and `/open` **before** `/{action}` so FastAPI never routes downloads into the pause/resume/cancel handler.

---

## 4. Legacy Root Prototype (`client/`, `server/`, `common/`)

The repository root preserves the earlier PyQt6 single-port raw-TCP remote video transcode (`FFmpegEngine`) and matrix compute (`TorchComputeEngine`) prototype using length-prefixed frames on `TCP :7575` (`desktop_hub.py`, `server/daemon.py`, `client/watcher.py` Clipchamp watch folder).
