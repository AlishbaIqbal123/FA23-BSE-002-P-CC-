# LANShare — Browser-Style LAN & Wi-Fi File/Folder Transfer With Built-In Network Setup

**LANShare** (`LAN_Transfer_LANShare/`) is a standalone peer-to-peer file, video, and folder transfer, chat, and WebRTC video/screen-sharing application available both as a **live Vercel Web App (PWA)** and a **single offline Windows executable (`LANShare.exe`)** with zero `.bat` files.

> ### Live Web App — Instant Cloud Rooms, Chat, File Relay & Video/Screen Share (Desktop & Mobile PWA)
> - **[Open Live Web App on Vercel (`https://own-whatsapptransfer.vercel.app/`)](https://own-whatsapptransfer.vercel.app/)**
> - **[Super Admin Console (`https://own-whatsapptransfer.vercel.app/?admin=1`)](https://own-whatsapptransfer.vercel.app/?admin=1)** — Manage rooms, users, bans, relayed files, global policies, announcements, and audit logs.
> - Works on desktop and mobile browsers (installable as a PWA) with automatic same-Wi-Fi room pairing, parallel chunked file sharing, voice notes, and simultaneous camera + screen sharing.

> ### Direct Download — Portable Windows App (`LANShare.exe`, 32.7 MB, No Python Needed)
> - **[1-Click Direct Download (`LANShare.exe` for Windows 10/11)](https://github.com/AlishbaIqbal123/FA23-BSE-002-P-CC-/releases/latest/download/LANShare.exe)**
> - **[View Official Release (`v1.0.0`) & Release Notes](https://github.com/AlishbaIqbal123/FA23-BSE-002-P-CC-/releases/tag/v1.0.0)**
> - Also tracked in the repository at [`LAN_Transfer_LANShare/dist/LANShare/LANShare.exe`](https://github.com/AlishbaIqbal123/FA23-BSE-002-P-CC-/blob/main/LAN_Transfer_LANShare/dist/LANShare/LANShare.exe) — download, double-click on both PCs, and start sharing immediately over Wi-Fi or Direct LAN.

```text
  CLIENT / SENDER PC                                   SERVER / RECEIVER PC
  +-------------------------------------+              +-------------------------------------+
  | Browser-Style UI (127.0.0.1:8446)   |  TCP :9443   | Browser-Style UI (127.0.0.1:8446)   |
  | • Dual Mode / Client / Server Role  | ===========> | • Dual Mode / Server / Client Role  |
  | • Direct LAN (Cable) or Same Wi-Fi  |  256 KiB     | • Listener on 0.0.0.0:9443          |
  | • Omnibox + InfoBar + Toasts        | <=========== | • FT_PROGRESS Live Sync ACKs         |
  | • Built-In UAC Network LAN Setup    |  UDP :37021  | • SHA-256 Verify + Unzip Stream     |
  +-------------------------------------+              +-------------------------------------+
```

---

## Live Demo, Synced Progress Comparison & Screenshots

### Top / Bottom Synchronized Transfer & Messaging Demo (Sender Top vs. Receiver Bottom)
Both recordings are synchronized frame-for-frame to demonstrate real-time **`FT_PROGRESS` client ↔ server progress lockstep** alongside **live bidirectional `FT_CHAT` messaging**:

- **LinkedIn & Facebook Combined Top/Bottom Video:** [`LANShare_LinkedIn_Top_Bottom_Comparison.mp4`](Screenshot%20and%20recording/LANShare_LinkedIn_Top_Bottom_Comparison.mp4) (`1600×1824`, H.264 `yuv420p`, Top = Sender PC, Bottom = Receiver PC)
- **Raw Sender Recording (Transfer + Messages):** [`Sender and msgs.mp4`](Screenshot%20and%20recording/Sender%20and%20msgs.mp4)
- **Raw Receiver Recording (Receive + Messages):** [`Recieving and msg .mp4`](Screenshot%20and%20recording/Recieving%20and%20msg%20.mp4)

![LANShare Top-Bottom Synchronized Transfer & Messaging Preview](Screenshot%20and%20recording/LANShare_Sync_Preview.gif)

### Live Client ↔ Server Progress Sync (`192.168.100.3` ↔ `192.168.100.27`)

| Sender / Client PC (`192.168.100.3`) | Receiver / Server PC (`192.168.100.27`) |
|---|---|
| ![Sending Progress](Screenshot%20and%20recording/sending%20progress.png) | ![Receiving Progress](Screenshot%20and%20recording/recieving%20progress.png) |
| Live progress ring (`~45.8%`), real-time throughput, ETA, `Synced Live` badge, and live waveform. | Server-confirmed receive progress (`~45.7%`), matching throughput and destination folder. |

### Live Bidirectional LAN & Wi-Fi Messaging (`FT_CHAT`)

![Bidirectional Messages — Top Sender & Bottom Receiver](Screenshot%20and%20recording/messages_sync.png)

*Instant peer-to-peer messaging and quick replies (`Ready to receive files!`, `Transfer received cleanly, thank you!`) working bidirectionally across both PCs.*

### Dual Network Mode Selector & SHA-256 Verified Multi-File Receive

![Receiver Network Mode Cards and Completed Multi-File Transfer](Screenshot%20and%20recording/Screenshot%202026-12-05%20144153.png)

*Two explicit connection paths (**Through Direct LAN (Ethernet)** vs. **Through Same Wi-Fi**), live adapter detection (`psutil`), peer discovery pills, and `100.0% Complete` SHA-256 verified folder transfer (`drawing`, 5 files).*

---

## Key Capabilities

1. **Two Explicit Connection Paths (`Through Direct LAN` & `Through Same Wi-Fi`)**
   - Inspects physical adapters in-process via `psutil` (`shared/netinfo.py`), strictly filtering virtual/pseudo-adapters (`VMware`, `Hyper-V`, `Wi-Fi Direct`, `Bluetooth`, etc.) and separating wired Ethernet from Wi-Fi without PowerShell timeouts or mode flickering.
   - UDP discovery (`:37021`) advertises both `lan_ip` and `wifi_ip` so peers connect on the exact selected interface.
2. **Real-Time Client ↔ Server Performance & Percentage Sync (`FT_PROGRESS`)**
   - Receiver streams `FT_PROGRESS` frames over the active TCP connection (at every integer percentage milestone, every 120 ms, and on `verifying`/`extracting`/`complete` transitions).
   - Client updates its progress ring, percentage readout, `MB/s` speed, ETA, stage chips, and live `<canvas>` throughput waveform directly from server-confirmed bytes.
3. **WhatsApp-Style Peer Chat, Voice-to-Text & Offline Voice Notes (`FT_CHAT`)**
   - Unified WhatsApp-inspired 3-pane workspace with 1-to-1 and broadcast messaging (`FT_CHAT`), **Voice-to-Text dictation** (microphone), **100% offline Voice Note recording** with inline `<audio>` playback, customizable **Device Display Name**, and live delivery ticks (`✓✓`).
   - Multi-device file/folder transfer (`send_path_multi`) lets you select one or all devices on the same network and send concurrently with an always-visible live progress bar.
4. **Modern Reactive Offline UI With Light & Dark Mode (`web/lanshare.html` + `web/lanshare.css`)**
   - Far-left icon rail (`Chats & File Transfer`, `Receive & Save Folder`, `History`, `LAN Setup`), searchable device list with avatars & online dots, crisp inline SVG icons, Light Mode default with Dark Mode toggle, and 4-layer `no-store` cache busting.
   - 100% offline assets with zero external URLs.
5. **Single-EXE Packaging & Automatic First-Run UAC Firewall Setup**
   - `LANShare.exe` automatically checks and configures Windows Firewall rules (`TCP 9443`, `UDP 37021`, `ICMP`, and `LANShare.exe`) on first launch via Windows UAC—no manual terminal commands needed—and includes the full **LAN & Firewall Setup** tab (`192.168.50.1` / `192.168.50.2` wizard, custom IP, link test, and DHCP revert).

---

## Layout

```text
LAN_Transfer_LANShare/
  lanshare/                  protocol.py (binary TCP framing + UDP discovery), engine.py (Sender/Receiver + FT_PROGRESS),
                             web_app.py (FastAPI local UI + UAC netsetup bridge)
  shared/                    constants.py (ports 9443/37021, cable subnet), netinfo.py, web_launcher.py
  web/                       Offline browser-style UI (lanshare.html, lanshare.css)
  tools/                     netsetup.py (Ethernet/Wi-Fi IP & firewall setup), build_exe.py (single LANShare.exe bundler)
  tests/                     6 automated tests (test_lanshare.py, test_netsetup.py)
  docs/                      PRD, Architecture, Protocol, Network, and Testing specifications
  Screenshot and recording/  Live screenshots, Top/Bottom LinkedIn comparison MP4, animated GIF, raw recordings
```

---

## Quick Start

### Option A: Single Portable Executable (`dist/LANShare/LANShare.exe`) — No Python Needed
1. Copy `LANShare.exe` to both Windows PCs and double-click it (opens `http://127.0.0.1:8446`).
2. If using a direct Ethernet cable without a router, open **Network & LAN Setup** in the browser UI and click **Setup This PC as Server (192.168.50.1 + Firewall)** on one PC and **Setup This PC as Client (192.168.50.2 + Firewall)** on the other (accept the Windows UAC prompt).
3. Select **Through Direct LAN (Ethernet)** or **Through Same Wi-Fi**, switch role if desired, pick a file or folder, and click **Start Transfer**.

### Option B: Run from Python Source
```powershell
cd LAN_Transfer_LANShare
pip install -r requirements.txt
python lanshare/web_app.py                     # Dual mode UI on http://127.0.0.1:8446
python -m pytest tests -v -p no:cacheprovider  # Run all 6 LANShare tests
```

---

## Documentation Index

| Document | Scope |
|---|---|
| [`DESKTOP_USER_GUIDE.md`](DESKTOP_USER_GUIDE.md) | Step-by-step user guide for `LANShare.exe`, Direct LAN vs. Same Wi-Fi, and Network Setup |
| [`REPORT.md`](REPORT.md) | Engineering report covering framing, FT_PROGRESS sync, adapter classification, UAC setup, and verification |
| [`docs/PRD.md`](docs/PRD.md) | Product requirements and acceptance criteria |
| [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) | Module map, full-duplex TCP progress sync, and UAC self-elevation design |
| [`docs/PROTOCOL.md`](docs/PROTOCOL.md) | Binary TCP frames (`:9443`), UDP discovery (`:37021`), and local HTTP `/local/lanshare/*` API |
| [`docs/NETWORK.md`](docs/NETWORK.md) | Direct Ethernet (`192.168.50.x`), Same Wi-Fi setup, Windows Firewall rules, and troubleshooting |
| [`docs/TESTING.md`](docs/TESTING.md) | Automated `pytest` breakdown (**6 tests**) and isolated standalone `LANShare.exe` verification |
