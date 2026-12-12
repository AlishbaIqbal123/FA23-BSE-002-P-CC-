# Engineering Report: LANShare — Offline LAN & Wi-Fi File/Folder Transfer

## 1. Executive Summary

**LANShare** (`LAN_Transfer_LANShare/`) is a standalone, browser-styled peer-to-peer file, video, and folder transfer application built for Windows and Python environments. It operates over either a **direct Ethernet cable** or the **same Wi-Fi network** without internet access, and compiles into a single self-contained executable (`LANShare.exe`) with built-in UAC network setup and no `.bat` wrapper scripts.

| Component / Capability | Implementation |
|---|---|
| **Transport Options** | Dual explicit modes in `shared/netinfo.py` & `lanshare/protocol.py`: **Direct LAN (Ethernet)** (`kind == "ethernet"`) and **Same Wi-Fi** (`kind == "wifi"`) |
| **Adapter Inspection** | Fast in-process `psutil` adapter enumeration (`_psutil_adapters`, 5s cache) with strict virtual/pseudo-adapter filtering (`*`, `VMware`, `vEthernet`, `Bluetooth`, VPNs) and PowerShell/socket fallback |
| **Transfer Protocol** | Length-prefixed TCP framing on `TCP :9443` with 256 KiB streaming chunks, per-file SHA-256 verification, optional `.zip` folder streaming, and graceful `FT_PING`/0-byte/HTTP probe handling |
| **Client-Server Sync** | Full-duplex `FT_PROGRESS` frames sent from Receiver to Sender at integer-% milestones, 120 ms intervals, and stage transitions, paired with `TCP_NODELAY=1` and `SO_SNDBUF=256 KiB` |
| **Peer Discovery** | Interface-bound UDP broadcast + `/24` unicast probes (`UDP :37021`, `LANSHARE_DISCOVER_V1` / `LANSHARE_PEER_V1`) plus ARP-cached TCP `FT_PING` (`:9443`) fallback, self-IP exclusion, and deduplication |
| **Browser-Style Offline UI** | Pure local `web/lanshare.html` + `web/lanshare.css` (zero external URLs): **Light Mode** default + Dark Mode toggle, tab strip, navigation history, `lanshare://` omnibox, downloads ring flyout, bookmarks bar, InfoBar, toast stack, `/favicon.ico`, and foreground Windows Explorer launch (`_open_folder_windows`) |
| **Built-In UAC Network Setup** | `tools/netsetup.py` integrated via `/local/lanshare/netsetup` and `--netsetup-exec` self-elevation (`ShellExecuteExW` `runas`) |
| **Packaging & Verification** | Single `dist/LANShare/LANShare.exe` via `tools/build_exe.py`; **6/6** automated pytest tests (including multi-device parallel transfer, `FT_CHAT` messaging, and `no-store` UI cache checks) + isolated standalone `.exe` verification |

---

## 2. Key Engineering Solutions

1. **Non-Blocking In-Process Adapter Detection (`shared/netinfo.py`, `shared/constants.py`)**
   - Replacing periodic PowerShell subprocess calls with in-process `psutil.net_if_stats()` / `net_if_addrs()` (`_psutil_adapters()`) eliminated subprocess timeouts that previously caused Wi-Fi/Ethernet status flickering and unwanted mode switches.
   - `VIRTUAL_ADAPTER_HINTS`, `_is_virtual()`, and strict `kind == "ethernet"` filtering prevent pseudo-adapters (`Local Area Connection*`, `VMware VMnet1/VMnet8`, `vEthernet`, `Bluetooth`) from impersonating a wired LAN cable.
   - `web_app.py` initializes `net_cache` synchronously at startup and keeps `_refresh_net()` from auto-switching away from an available or user-selected mode.
2. **Bidirectional Progress Synchronization (`lanshare/engine.py`, `lanshare/protocol.py`)**
   - `send_path()` spawns a dedicated socket reader thread on the same TCP connection to receive `FT_PROGRESS` frames from `LanShareReceiver._handle_conn()` while streaming chunks.
   - Bounding `SO_SNDBUF` to 256 KiB prevents the OS send buffer from racing ahead of disk writes/verification on the Receiver, keeping Client and Server percentages (`%`), throughput (`MB/s`), and ETA synchronized.
   - `recv_initial_frame()` and `FT_PING` let peer connectivity checks (**Test Peer**, **Link Test**) verify TCP `:9443` without causing false `ERROR: Socket closed prematurely` toasts or error history rows.
3. **Resilient Multi-Layer Peer Discovery (`lanshare/protocol.py`)**
   - `discover_peers()` binds UDP discovery sockets explicitly to the active physical Wi-Fi/Ethernet adapter IPs, sends both broadcast and `/24` unicast UDP probes, falls back to TCP `FT_PING` across ARP neighbors on `:9443`, filters out local host IPs, and deduplicates peer entries.
4. **Browser UX, Light/Dark Mode & Foreground Save Folder (`web/lanshare.html`, `web/lanshare.css`, `lanshare/web_app.py`)**
   - Added a **Light Mode** default (`[data-theme="light"]`) with persisted **Dark Mode** toggle (`#theme-btn`) and theme-aware `<canvas>` charts, served `/favicon.ico` + DevTools well-known endpoint cleanly (`200 OK`), and implemented `_open_folder_windows()` (`explorer.exe /n,` + Win32 `SetForegroundWindow`) so **Open Save Folder** reliably opens in front of the app window.
5. **Single-EXE UAC Self-Elevation (`lanshare/web_app.py`, `tools/netsetup.py`)**
   - Running the browser UI non-elevated preserves normal desktop file pickers and browser behavior, while clicking any IP/firewall/revert action invokes the same `LANShare.exe` with `--netsetup-exec` via `ShellExecuteExW("runas")`, captures the JSON output log, and immediately refreshes UI adapter state.

---

## 3. Verification Summary

- `cd LAN_Transfer_LANShare; python -m pytest tests -v -p no:cacheprovider`: **6 passed** (`test_lanshare.py` [4] + `test_netsetup.py` [2]).
- `python tools/build_exe.py` (`LAN_Transfer_LANShare/`): Produces standalone `LAN_Transfer_LANShare/dist/LANShare/LANShare.exe`.
- Isolated standalone `.exe` verification: Verified `LANShare.exe` launched from an empty temporary directory serves `/` (`data-theme="light"`), `/static/lanshare.css` (`[data-theme="dark"]`), `/favicon.ico`, `/local/lanshare/status` (steady Wi-Fi without false LAN), `/local/lanshare/mode`, `/local/lanshare/role`, `/local/lanshare/test-peer`, and `/local/lanshare/netsetup` dry-runs.
