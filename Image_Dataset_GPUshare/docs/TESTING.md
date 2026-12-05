# Testing & Verification — GPUshare

The **GPUshare** test suite (`Image_Dataset_GPUshare/tests/`) contains **27 automated tests** across 7 test modules.

```powershell
cd Image_Dataset_GPUshare
python -m pytest tests -v -p no:cacheprovider
```

Runs against both **PyTorch + OpenCV** when installed AND the portable CPU fallback (`NumPyClassifier` + `Pillow` + `ZIP`) when PyTorch is excluded.

| File | Tests | What It Verifies |
|---|---|---|
| `tests/test_netsetup.py` | 2 | Wired Ethernet priority, Wi-Fi fallback routing (`netinfo`), and firewall command dry-run (`7575`, `37020`) |
| `tests/test_phase1.py` | 3 | Loopback UDP discovery (`37020`), subnet/IP validation, SPKI TLS cert pinning & pairing |
| `tests/test_phase2.py` | 4 | Pairing brute-force lockout, 4 MB resumable chunk upload & SHA-256 tamper rejection, FIFO queue, 4 GB / 8 GB adaptive batching |
| `tests/test_phase3_4.py` | 2 | E2E labeled + unlabeled image dataset upload, ResNet-18 training, `telemetry.viz` + final `metrics`, `report.pdf` + `model.pt` artifacts, 4-tier query image matching, and CPU-vs-GPU benchmark probe |
| `tests/test_phase5_gui.py` | 2 | Headless PySide6 Server/Client window instantiation and live background `QThread` training against Server |
| `tests/test_schemas.py` | 9 | `JobState` transition matrix, path traversal / absolute path rejection (`ManifestEntry`), labeled vs. unlabeled auto-detection |
| `tests/test_web_ui.py` | 5 | Zero external URL check on HTML/CSS/JS, Server & Client UI `/local/*` endpoints, `netviz.js` serving & UI DOM hooks, Results & PDF/model download (`model.pt`), `/local/jobs`, and E2E Remote Compression Offload with SHA-256 verification |
