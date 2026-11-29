# Network Protocol & API Reference

This document specifies all wire protocols and HTTP/REST interfaces used by **GPUshare**, **LANShare**, and the legacy root RDO daemon.

---

## 1. GPUshare HTTPS / WSS Gateway (`gpushare/server/api.py`, Port `7575`)

All remote traffic between Client and Server uses TLS over TCP `7575` with SPKI fingerprint pinning, private-LAN subnet enforcement (`127.0.0.0/8`, `10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`, `169.254.0.0/16`), and Bearer tokens (`Authorization: Bearer <token>`) issued after 6-digit pairing.

### 1.1 UDP Auto-Discovery (`UDP :37020`)
- Client broadcasts `GPUSHARE_DISCOVER_V1` on `255.255.255.255:37020` and active adapter broadcast addresses.
- Active Server answers with `GPUSHARE_ANNOUNCE_V1:<json>` containing `server_id`, `hostname`, `ip`, `port` (`7575`), `spki_sha256`, `gpu_name`, `vram_mb`, and `cuda`.

### 1.2 REST & WebSocket Endpoints (`/v1/*`)

| Endpoint | Method | Auth | Purpose |
|---|---|---|---|
| `/v1/health`, `/v1/handshake` | `GET` | No | Hardware capabilities, queue depth, TLS SPKI fingerprint |
| `/v1/pair` | `POST` | Code | Exchanges `{code, client_id}` -> Bearer token (`{token, server_id, gpu_name, ...}`; rate-limited lockout) |
| `/v1/datasets` | `POST` | Bearer | Registers `Manifest` (`version`, `name`, `entries[]`) and returns `BatchPlan` (4 MB tar chunks) |
| `/v1/datasets/{id}/batches/{idx}/chunks/{c}` | `PUT` | Bearer | Uploads content chunk for resumable staged transfer |
| `/v1/datasets/{id}/batches/{idx}/commit` | `POST` | Bearer | Verifies staged chunk digests and commits batch |
| `/v1/datasets/{id}/finalize` | `POST` | Bearer | Runs `prep.py` validation, 64-bit `dHash`, 256px/128px cache, and stratified splits |
| `/v1/datasets/{id}` | `GET` | Bearer | Dataset summary & counts |
| `/v1/jobs` | `POST` / `GET` | Bearer | Submit `JobConfig` or list all jobs with status |
| `/v1/jobs/{job_id}` | `GET` | Bearer | Job state, epochs, artifacts, and `telemetry` (with `artifacts/metrics.json` fallback) |
| `/v1/jobs/{job_id}/{pause,resume,cancel}` | `POST` | Bearer | Transition queued/training job |
| `/v1/jobs/{job_id}/artifacts` | `GET` | Bearer | List artifact records for job |
| `/v1/jobs/{job_id}/artifacts/{kind}` | `GET` | Bearer | Download artifact (`metrics`, `history`, `curves`, `confusion`, `report`, `package`, `model.pt`, `model.ts`) |
| `/v1/jobs/{job_id}/events` | `WS` | Bearer/Local | Real-time JSON telemetry frames (`progress` / `done`) |
| `/v1/test` | `POST` | Bearer | Upload query image + `job_id`, `top_k`, `tau_high`, `tau_low` -> predicted label & 4-tier matches |
| `/v1/experiments` | `POST` / `GET` | Bearer | Run or list bounded CPU-vs-GPU comparison probes |
| `/v1/compress/run` | `POST` | Bearer | Multipart upload + `mode` (`auto`, `video`, `zip`, `max`) -> `{task_id, filename, out_name, original_bytes, compressed_bytes, reduction_pct, sha256, method}` |
| `/v1/compress/{task_id}/download` | `GET` | Bearer | Stream compressed output artifact back to Client |

### 1.3 Live Telemetry & Neuron-Graph Schema (`telemetry.json`)

Published at ≤4 Hz during training; final `metrics` and `tw.sticky["viz"]` are written **before** transitioning job state to `completed`:

```json
{
  "type": "progress | done",
  "job_id": "job-5ef848cd",
  "state": "training | completed",
  "epoch": 2,
  "epochs": 5,
  "step": 1,
  "steps_per_epoch": 3,
  "images_trained": 48,
  "total_images": 120,
  "percent": 40.0,
  "loss": 1.0421,
  "val_loss": 0.9912,
  "val_acc": 0.6667,
  "throughput_img_s": 145.2,
  "eta_s": 1,
  "backend": "pytorch_cpu",
  "viz": {
    "mode": "cnn_pytorch | feature_classifier",
    "feature_acts": [0.42, 0.88, "... (12 values in 0..1)"],
    "links": [[0.31, 0.77, 0.19], "... (12 x shown_classes)"],
    "probs": [0.71, 0.19, 0.10],
    "classes": ["class_00", "class_01", "class_02"],
    "n_classes": 3,
    "weight_norm": 4.21
  },
  "metrics": {
    "accuracy": 0.91,
    "top5_accuracy": 1.0,
    "macro_f1": 0.90,
    "backend": "pytorch_cuda | pytorch_cpu | numpy_cpu_fallback"
  }
}
```

---

## 2. Local Client & Server Web UI Bridges

- **Server UI (`gpushare/server/web_app.py`, `http://127.0.0.1:8444`)**: `GET /local/status`, `POST /local/toggle`, `POST /local/jobs/{id}/{pause|resume|cancel}`, `POST /local/open-data`, `POST /local/open-compress`.
- **Client UI (`gpushare/client/web_app.py`, `http://127.0.0.1:8445`)**: `GET /local/discover`, `POST /local/pair`, `POST /local/browse-folder`, `POST /local/scan`, `POST /local/upload`, `GET /local/upload/status`, `POST /local/submit`, `GET /local/jobs`, `GET /local/job/{id}`, `POST /local/job/{id}/download`, `GET /local/job/{id}/file/{kind}`, `POST /local/job/{id}/open-pdf`, `POST /local/job/{id}/open`, `POST /local/job/{id}/{pause|resume|cancel}`, `POST /local/match`, `GET /local/thumb`, `POST /local/benchmark`, `POST /local/compress`, `GET /local/compress/download/{filename}`, `POST /local/compress/open`. *(Note: `/download`, `/file/{kind}`, `/open-pdf`, and `/open` are registered ahead of `/{action}`.)*

---

## 3. LANShare Framing (`gpushare/lanshare/protocol.py`, `TCP :9443` / `UDP :37021`)

- **Discovery:** UDP broadcast `LANSHARE_DISCOVER_V1` → `LANSHARE_PEER_V1:<json>` on port `37021`.
- **TCP Transfer (`9443`):** Length-prefixed frames (`1-byte type` + `4-byte big-endian length`, `1 MiB` payload chunks) supporting raw files, recursive directory trees, or `.zip` archives.

---

## 4. Legacy Root Raw-TCP Protocol (`common/protocol.py`, `TCP :7575` / `UDP :7576`)

The root RDO prototype uses length-prefixed binary framing (`1-byte` frame type + `4-byte` big-endian payload length, capped at `MAX_FRAME_PAYLOAD = 1 MiB`) for `HELLO` (`0x01`) / `HELLO_ACK` (`0x02`), raw byte upload streams (`UPLOAD_BEGIN`..`UPLOAD_END`), `JOB_SUBMIT` (`0x09`), monotonic `PROGRESS` (`0x0C`), and `256 KiB` `DOWNLOAD_CHUNK` (`0x16`) transfers.
