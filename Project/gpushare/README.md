# GPUshare

LAN-based remote CNN training and content-based image matching over a direct Ethernet cable (no internet required). Implemented cleanly inside `gpushare/`.

## Layout
```
shared/          constants, pydantic schemas, adapter analysis (netinfo), UDP discovery, TLS/pairing, Qt themes
server/
  app.py         PySide6 Server desktop GUI (4 tabs + system-tray background mode)
  api.py         FastAPI HTTPS/WSS gateway (/v1/pair, /v1/datasets, /v1/jobs, /v1/test, /v1/experiments)
  db.py          SQLite WAL metadata store (datasets, images, upload_batches, jobs, epochs, artifacts, experiments)
  storage.py     Content-addressed object store + resumable 4 MB chunked tar staging
  prep.py        OpenCV / Pillow parallel decoder, 64-bit dHash, 256px/128px cache, stratified splits
  job_manager.py GPU capability probe, 4GB/8GB adaptive batching, persisted FIFO queue + GPU lock
  benchmark.py   Bounded CPU vs GPU comparison probe + speedup chart
  runtime.py     Wires FastAPI, JobManager, Trainer, Retrieval Index, and WebSocket hub
  trainer/       PyTorch CUDA (AMP + TorchScript) & NumPy fallback trainer + 4 Hz telemetry + PDF report
  retrieval/     FAISS IndexFlatIP (with NumPy/PyTorch fallback) + 4-tier query matching
client/
  app.py         PySide6 Client desktop GUI (7 tabs: Connect, Dataset, Configure, Transfer, Monitor, Results, Test & Match)
  worker.py      QThread background worker isolating all network & disk I/O
  transfer.py    Parallel manifest builder & 4-stream resumable chunked uploader
tools/
  netsetup.py    Analyze, edit, firewall, test, and revert wired LAN IPs on both machines
  make_fixture.py Synthetic dataset generator (labeled, unlabeled, duplicates, corrupt files)
  build_exe.py   PyInstaller packager for GPUshare-NetSetup.exe, GPUshare-Server.exe, GPUshare-Client.exe
tests/           Unit, integration, e2e, and headless PySide6 GUI tests (18/18 passing)
```

## Direct-Cable IP Setup (Run on BOTH Machines as Administrator)
```powershell
cd gpushare
python tools/netsetup.py analyze
python tools/netsetup.py wizard --role server   # GPU PC -> 192.168.50.1/24 + firewall
python tools/netsetup.py wizard --role client   # Laptop -> 192.168.50.2/24 + firewall + test
python tools/netsetup.py revert                 # Restore previous IP / DHCP
```

## Running from Source
```powershell
cd gpushare
python server/app.py --auto-start    # On GPU workstation
python client/app.py                 # On Client laptop
python -m pytest tests -v            # Run full test suite (18 passed)
```

## Building Shareable Windows Executables
```powershell
cd gpushare
python tools/build_exe.py
```
Outputs `dist/GPUshare/` and `dist/GPUshare-portable.zip` containing `GPUshare-NetSetup.exe`, `GPUshare-Server.exe`, and `GPUshare-Client.exe`.
