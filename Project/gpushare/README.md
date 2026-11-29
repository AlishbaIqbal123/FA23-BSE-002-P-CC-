# GPUshare

LAN-based remote CNN training, content-based image matching, LANShare file transfer, and discreet remote file/video compression offload over a direct Ethernet cable or same Wi-Fi network (no internet required). Implemented inside `gpushare/`.

## Layout
```text
shared/          constants (API :7575, UDP :37020), pydantic schemas, adapter analysis (netinfo),
                 UDP discovery, TLS/pairing, Qt themes
server/
  web_app.py     Offline Server Web UI (port 8444): Dashboard, Job Queue, Live CNN Monitor, Artifacts,
                 and discreet corner Compression & Offload Monitor
  app.py         PySide6 Server desktop GUI (4 tabs + system-tray background mode)
  api.py         FastAPI HTTPS/WSS gateway (/v1/pair, /v1/datasets, /v1/jobs, /v1/test,
                 /v1/experiments, /v1/compress/run, /v1/compress/{task_id}/download)
  compress.py    Remote file/video compression engine (FFmpeg H.264 CRF 28 for video when installed,
                 with ZIP Deflate-9 / LZMA fallback + SHA-256 verification)
  db.py          SQLite WAL metadata store (datasets, images, upload_batches, jobs, epochs, artifacts, experiments)
  storage.py     Content-addressed object store + resumable 4 MB chunked tar staging
  prep.py        OpenCV / Pillow parallel decoder, 64-bit dHash, 256px/128px cache, stratified splits
  job_manager.py GPU capability probe, 4GB/8GB adaptive batching, persisted FIFO queue + GPU lock
  benchmark.py   Bounded CPU vs GPU comparison probe + speedup chart
  runtime.py     Wires FastAPI, JobManager, Trainer, Retrieval Index, and WebSocket hub
  trainer/       PyTorch CUDA (AMP + TorchScript) & NumPy fallback trainer + 4 Hz telemetry + PDF report
  retrieval/     FAISS IndexFlatIP (with NumPy/PyTorch fallback) + 4-tier query matching
client/
  web_app.py     Offline Client Web UI (port 8445): Connect, Dataset, Configure, Transfer, Monitor,
                 Results & Report (metrics, PDF report, curves/confusion previews), Query Match,
                 and discreet corner Remote Compression Offload
  app.py         PySide6 Client desktop GUI (7 tabs)
  worker.py      QThread background worker isolating all network & disk I/O
  transfer.py    Parallel manifest builder & 4-stream resumable chunked uploader
lanshare/
  web_app.py     Direct LANShare peer-to-peer file & folder transfer app
web/             Offline HTML/CSS/JS assets (client.html, server.html, lanshare.html, styles.css,
                 netviz.js = animated neuron graph + chart helpers)
tools/
  netsetup.py    Analyze, edit, firewall, test, and revert wired Ethernet / Wi-Fi LAN IPs on both machines
  make_fixture.py Synthetic dataset generator (labeled, unlabeled, duplicates, corrupt files)
  build_exe.py   PyInstaller packager for GPUshare-NetSetup.exe, GPUshare-Server.exe,
                 GPUshare-Client.exe, GPUshare-LANShare.exe, and GPUshare-portable.zip
tests/           Unit, integration, e2e, web UI, and headless PySide6 GUI tests (29/29 passing)
```

## Key Features
- **Wired Ethernet First + Wi-Fi Fallback:** Works over a direct Ethernet cable (`192.168.50.1/24` ↔ `192.168.50.2/24`, TCP `:7575` + UDP `:37020`) or any shared Wi-Fi / LAN subnet.
- **Server-Side CNN Training & Live Telemetry:** All training executes on the Server (`0%` Client compute load) with live progress bar, CNN pipeline stage indicators, loss/accuracy SVG charts, and queue visibility on both UIs.
- **Live Neuron-Graph Monitor (Client page 5 + Server Live Monitor):** an animated HTML5 canvas (`web/netviz.js`) shows image input → 12 feature groups (brightness = real activation) → class neurons (size = real probability), with line thickness = learned weight strength and moving dots for data flow. Both the PyTorch CNN (`mode: "cnn_pytorch"`, using 512-d `model.embed` + `model.head` weights) and the NumPy fallback trainer (`mode: "feature_classifier"`) emit live `viz` snapshots via `telemetry.json`. When no data has arrived yet the graph is labelled "waiting / illustrative". Loss is charted live per batch and accuracy per epoch.
- **Results & Report (`6. Results & Report`):** Displays Test Accuracy, Top-5 Accuracy, Macro F1, and Backend (with meters); a job selector loads any finished job, even after a page reload; downloads `model.pt`, `report.pdf`, `curves.png`, `confusion.png`, `metrics.json`, and `package.zip` to `results/<job_id>/`; provides **Open PDF Report**, **Open Results Folder**, direct download links, inline chart previews, and clear success/error notices. The server now publishes final metrics before marking a job `completed`, and `/v1/jobs/{id}` falls back to `metrics.json`.
- **Transfer views:** Client page 4 and the Server "Incoming Dataset Transfer" card show a progress ring, step chips (scan → send → verify → ready) and sent / remaining / speed / ETA tiles.
- **Discreet Corner Remote Compression Offload:** A subtle bottom-right corner button (`.corner-trigger`) on both Client and Server Web UIs opens a dedicated compression modal to send any file or video to the Server, compress it (`FFmpeg` H.264 CRF 28 for video when available, else `ZIP` Deflate/LZMA), download the result back into `results/compressed/` with SHA-256 verification, and monitor tasks on the Server.

## Direct-Cable IP Setup (Run on BOTH Machines as Administrator)
```powershell
cd gpushare
python tools/netsetup.py analyze
python tools/netsetup.py wizard --role server   # GPU PC -> 192.168.50.1/24 + firewall (:7575, :37020)
python tools/netsetup.py wizard --role client   # Laptop -> 192.168.50.2/24 + firewall + link test
python tools/netsetup.py revert                 # Restore previous IP / DHCP
```

## Running from Source
```powershell
cd gpushare
python server/web_app.py            # Server Web UI (http://127.0.0.1:8444, API HTTPS :7575)
python client/web_app.py            # Client Web UI (http://127.0.0.1:8445)
python lanshare/web_app.py --role server   # LANShare Receiver UI (http://127.0.0.1:8446)
python lanshare/web_app.py --role client   # LANShare Sender UI (http://127.0.0.1:8447)
python -m pytest tests -v           # Run full test suite (29 passed)
```

## Building Shareable Windows Executables
```powershell
cd gpushare
python tools/build_exe.py
```
Outputs `dist/GPUshare/` and `dist/GPUshare-portable.zip` containing `GPUshare-NetSetup.exe`, `GPUshare-Server.exe`, `GPUshare-Client.exe`, and `GPUshare-LANShare.exe`.
