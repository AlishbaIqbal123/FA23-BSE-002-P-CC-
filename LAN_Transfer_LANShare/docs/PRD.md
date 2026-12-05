# Product Requirements Document (PRD) — LANShare

## 1. Problem Statement

Transferring large videos, datasets, and nested folders between two nearby PCs over USB drives is slow and error-prone, while cloud uploads fail offline. **LANShare** (`LAN_Transfer_LANShare/`) provides a zero-internet, browser-style peer-to-peer transfer application that works reliably over either a **direct Ethernet cable** or the **same Wi-Fi network**, synchronizes transfer progress in real time between Sender and Receiver, alerts users clearly on network misconfigurations, and packages all transfer and network setup tools into **one standalone Windows executable (`LANShare.exe`)**.

---

## 2. Primary Goals

| # | Goal | Verification |
|---|---|---|
| **G1** | Dual explicit transport selection: **Direct LAN (Ethernet)** and **Same Wi-Fi** | `test_lanshare.py`, `test_netsetup.py` |
| **G2** | Real-time Client ↔ Server percentage & performance synchronization (`FT_PROGRESS`) | `test_lanshare.py` |
| **G3** | Clear missing-IP, invalid-IP, and disconnected-network notifications (InfoBar + toasts) | `test_lanshare.py` |
| **G4** | Offline Chromium-inspired Browser UI (`lanshare.html`, `lanshare.css`) with Light/Dark mode and zero external URLs | `test_lanshare.py` |
| **G5** | Built-in UAC Network LAN Setup, **Open Save Folder**, and Role Switcher inside **one** `LANShare.exe` (no `.bat` files) | `test_lanshare.py`, standalone `.exe` check |

---

## 3. Functional Requirements

### FR1 Dual Network Mode Selection & Discovery (`shared/netinfo.py`, `lanshare/protocol.py`)
- Inspect physical adapters in-process via `psutil` (`_psutil_adapters`), strictly classifying `lan` (`kind == "ethernet"`) and `wifi` (`kind == "wifi"`), and filtering out virtual/pseudo-adapters (`VMware`, `VirtualBox`, `Hyper-V`, `vEthernet`, `WSL`, `Tailscale`, `ZeroTier`, `Docker`, `Bluetooth`, `*` hosted/Wi-Fi Direct adapters).
- Provide mode-scoped peer discovery via interface-bound UDP broadcast + `/24` unicast probes (`UDP :37021`) plus ARP-neighbor TCP `FT_PING` fallback (`TCP :9443`), excluding local host IPs and deduplicating peers.

### FR2 Synced TCP Streaming & Integrity (`lanshare/engine.py`)
- Stream files and recursive folders (raw or `.zip`) over `TCP :9443` in `256 KiB` chunks with per-file SHA-256 verification and atomic `.part` writes.
- Emit `FT_PROGRESS` frames from Receiver to Sender on integer percentage changes, 120 ms intervals, and stage transitions (`transferring`, `verifying`, `extracting`, `complete`), keeping Sender and Receiver UI progress rings and speeds synchronized.
- Handle `FT_PING` connectivity probes, empty 0-byte TCP port checks, and accidental HTTP browser hits on `:9443` gracefully without false receive errors.

### FR3 Network Alerts, Validation & Peer Testing (`lanshare/web_app.py`)
- Detect link-down Ethernet, disconnected Wi-Fi, `169.254.x.x` link-local IPs, and missing IPs via `network_alert`, without auto-switching away from an already-connected or user-selected mode.
- Reject missing/invalid IPv4 addresses, nonexistent paths, or disconnected local interfaces on `POST /local/lanshare/send`, and provide `POST /local/lanshare/test-peer` (`FT_PING`) to test TCP latency and receiver readiness.

### FR4 In-Browser Role Switcher, Explorer Integration & UAC Setup (`tools/netsetup.py`, `lanshare/web_app.py`)
- Allow switching between `both`, `server`, and `client` via `POST /local/lanshare/role`.
- Open the save destination reliably in foreground Windows Explorer via `POST /local/lanshare/open-save` (`_open_folder_windows`).
- Expose `POST /local/lanshare/netsetup` (`analyze`, `wizard`, `set`, `firewall`, `revert`, `test`) with automatic Windows UAC self-elevation (`--netsetup-exec`) when non-elevated.

---

## 4. Non-Functional Requirements

| # | Requirement | Implementation |
|---|---|---|
| **N1** | 100% offline UI assets | Zero `http://`, `https://`, or `cdn` references in `web/lanshare.html` and `web/lanshare.css`; `/favicon.ico` generated locally |
| **N2** | Single-executable portability | `tools/build_exe.py` builds standalone `dist/LANShare/LANShare.exe` with zero `.bat` files |
| **N3** | Path traversal protection | `safe_rel_path()` strips root, drive, `.` and `..` segments before writing received files |
