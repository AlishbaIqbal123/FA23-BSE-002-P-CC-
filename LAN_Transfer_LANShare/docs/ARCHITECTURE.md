# System Architecture — LANShare

## 1. Topology

Each instance of **LANShare** (`lanshare/web_app.py`) runs a local FastAPI + static-asset server (`127.0.0.1:8446` by default) serving an offline browser-style UI (`web/lanshare.html` + `web/lanshare.css`), paired with a background TCP/UDP transfer engine (`LanShareReceiver` + `send_path`):

```text
  Local Browser / App Window (http://127.0.0.1:8446)
       │
       ├── GET /                     -> web/lanshare.html (Light/Dark theme)
       ├── GET /static/lanshare.css  -> web/lanshare.css
       ├── GET /favicon.ico          -> Locally generated 16x16 PNG icon
       ├── /local/lanshare/*         -> lanshare/web_app.py
       │      ├── shared/netinfo.py       (In-process psutil LAN/Wi-Fi detection + 5s cache)
       │      ├── lanshare/protocol.py    (Bound UDP :37021 + FT_PING discovery & TCP framing)
       │      ├── lanshare/engine.py      (TCP :9443 Receiver + Sender + FT_PROGRESS sync)
       │      └── tools/netsetup.py       (In-process / UAC-elevated IP & firewall setup)
```

---

## 2. Module Map (`LAN_Transfer_LANShare/`)

| Module | Responsibility |
|---|---|
| `lanshare/protocol.py` | Binary TCP framing (`FT_META`..`FT_PING`), `recv_initial_frame()` 0-byte/HTTP probe guard, `256 KiB` `CHUNK_SIZE`, `safe_rel_path`, `sha256_file`, `PeerDiscoveryResponder`, bound UDP + unicast + ARP `FT_PING` `discover_peers()` |
| `lanshare/engine.py` | `LanShareReceiver` (`0.0.0.0:9443`) with clean `FT_PING`/probe handling, `send_path()` with `SO_SNDBUF=256 KiB` + reader thread for server-synced `FT_PROGRESS`, ZIP folder streaming, JSON transfer history |
| `lanshare/web_app.py` | FastAPI local UI bridge (`/local/lanshare/*`, `/favicon.ico`), synchronous startup network cache & non-jumping `_refresh_net()`, foreground Explorer `_open_folder_windows()`, top-most dialogs, `FT_PING` peer testing, `--netsetup-exec` UAC helper (`ShellExecuteExW`), `main()` entry point |
| `shared/constants.py` | `LANSHARE_TCP_PORT=9443`, `LANSHARE_UDP_PORT=37021`, `CABLE_SERVER_IP=192.168.50.1`, `CABLE_CLIENT_IP=192.168.50.2`, expanded `VIRTUAL_ADAPTER_HINTS` |
| `shared/netinfo.py` | In-process `psutil` adapter enumeration (5s cache, PowerShell/socket fallback), strict `ethernet` vs `wifi` classification, `network_modes_status()`, `mode_broadcast_addresses()`, `ip_for_peer()`, `primary_lan_ip()` |
| `shared/web_launcher.py` | Locates `web/` (source or PyInstaller `_MEIPASS`) and opens Edge/Chrome `--app` window or default browser |
| `tools/netsetup.py` | Adapter analysis, static IP setup (`gateway=none`, `metric=500`), Windows Firewall rules (`9443`, `37021`, ICMP), DHCP revert, `FT_PING` link test (`tcp_ok`), `run_netsetup_action()` |
| `tools/build_exe.py` | Builds single `--onefile --windowed` `dist/LANShare/LANShare.exe` with `psutil` bundled and zero `.bat` wrappers |
| `web/lanshare.html`, `lanshare.css` | Offline Chromium-style browser UI with Light Mode default + Dark Mode toggle, tabs, omnibox, InfoBar, toast notifications, synced progress rings/charts, and Network Setup UI |

---

## 3. Bidirectional TCP Progress Sync

1. `send_path()` opens a TCP connection to `(target_ip, 9443)` with `TCP_NODELAY=1` and `SO_SNDBUF=262144` so kernel buffering does not outpace the Receiver.
2. Before sending `FT_META`, `send_path()` starts a daemon reader thread on the same socket.
3. As `LanShareReceiver._handle_conn()` writes incoming chunks and verifies SHA-256 digests, it sends `FT_PROGRESS` JSON snapshots back over `conn` every integer percentage increase, every `120 ms`, and on `verifying`/`extracting`/`complete` transitions.
4. The Sender's reader thread updates `tx_state` immediately from each `FT_PROGRESS` frame until `FT_ACK` closes the transfer, ensuring both Client and Server UIs (polling at `250 ms` while active) display synchronized percentages, speeds, and stages.

---

## 4. Single-EXE UAC Elevation Flow

When `POST /local/lanshare/netsetup` is called for a system-modifying action (`wizard`, `set`, `firewall`, `revert`) with `dry_run=false` on Windows while non-elevated:
1. `web_app.py` writes the action JSON to a temporary input file and creates a temporary output file path.
2. `_run_elevated_netsetup()` invokes `ShellExecuteExW` (`lpVerb="runas"`, `nShow=0`) targeting `sys.executable` (`LANShare.exe`) with `--netsetup-exec <in> --netsetup-out <out>`.
3. The elevated child executes `run_netsetup_action()`, writes `{ok, exit_code, log, is_admin}` to `<out>`, and exits without binding any UI port or launching a browser.
4. The UI process waits for the child handle, forces `network_modes_status()` refresh, and returns the setup log + refreshed network status to the browser.
