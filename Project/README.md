# Distributed Computing & LAN Transfer Workspace

This workspace is cleanly separated into two independent applications plus the legacy Phase-1 PyQt6 prototype at the root:

| Project Folder | Purpose | Documentation & Entry Point |
|---|---|---|
| **[`gpushare/`](gpushare/README.md)** | **Distributed Image Dataset Training, Evaluation & Query Image Matching** (plus discreet corner remote compression offload) | [`gpushare/README.md`](gpushare/README.md), [`gpushare/DESKTOP_USER_GUIDE.md`](gpushare/DESKTOP_USER_GUIDE.md), [`gpushare/REPORT.md`](gpushare/REPORT.md), [`gpushare/docs/`](gpushare/docs/PRD.md) |
| **[`lanshare/`](lanshare/README.md)** | **Standalone Browser-Style LAN & Wi-Fi File/Folder Transfer** with real-time progress sync, network alerts, and built-in UAC Network LAN Setup (single `LANShare.exe`, no `.bat` files) | [`lanshare/README.md`](lanshare/README.md), [`lanshare/DESKTOP_USER_GUIDE.md`](lanshare/DESKTOP_USER_GUIDE.md), [`lanshare/REPORT.md`](lanshare/REPORT.md), [`lanshare/docs/`](lanshare/docs/PRD.md) |
| **Root (`client/`, `server/`, `common/`)** | **Legacy Phase-1 PyQt6 Remote Video/Compute Prototype** (`desktop_hub.py`, `Launch_*.bat`, `TCP :7575`) | [`benchmarks/RESULTS.md`](benchmarks/RESULTS.md), [`screenshots/README.md`](screenshots/README.md) |

---

## Quick Verification Commands

```powershell
# 1. LANShare standalone suite (5 tests)
cd lanshare
python -m pytest tests -v -p no:cacheprovider

# 2. GPUshare image dataset & matching suite (27 tests)
cd ..\gpushare
python -m pytest tests -v -p no:cacheprovider

# 3. Legacy root PyQt6 / TCP prototype suite (199 tests)
cd ..
python -m pytest tests -q -p no:cacheprovider
```
