# Protocol & Local API Reference — LANShare

## 1. Peer Discovery (`UDP :37021` + TCP `FT_PING :9443` Fallback)

- **UDP Probe (`discover_peers`):** Binds directly to each active physical adapter IP for the selected `mode` (`lan` or `wifi`) and sends `LANSHARE_DISCOVER_V1` to directed broadcasts, `255.255.255.255`, and unicast `/22`–`/30` subnet hosts (so routers that block wireless broadcast UDP still pass unicast discovery).
- **UDP Reply:** Active Receiver responds with `LANSHARE_PEER_V1:<json>`:
  ```json
  {
    "hostname": "SERVER-PC",
    "ip": "192.168.50.1",
    "lan_ip": "192.168.50.1",
    "wifi_ip": "192.168.1.42",
    "port": 9443
  }
  ```
- **TCP Fallback (`_tcp_ping_peer`) & Filtering:** Any neighbor in the OS ARP cache on the active subnet that did not reply to UDP is probed concurrently via TCP `FT_PING` on `LANSHARE_TCP_PORT` (`9443`). Local host IPs are excluded and results are deduplicated by `(ip, port)`.

---

## 2. TCP Binary Framing (`TCP :9443`)

Every frame is prefixed with a 5-byte big-endian header: `>BI` (`1-byte msg_type`, `4-byte payload_length`), followed by `payload_length` bytes (`CHUNK_SIZE = 256 KiB` for `FT_FILE_DATA`). Incoming connections pass through `recv_initial_frame()`, which exits cleanly on 0-byte port checks and replies with a plain-text status response if opened in a web browser via HTTP.

| Frame ID | Constant | Direction | Payload |
|---|---|---|---|
| `1` | `FT_META` | Sender → Receiver | JSON `{root_name, compressed, total_bytes, file_count, mode}` |
| `2` | `FT_FILE_HDR` | Sender → Receiver | JSON `{rel_path, size, sha256}` |
| `3` | `FT_FILE_DATA` | Sender → Receiver | Raw file chunk bytes (≤256 KiB) |
| `4` | `FT_FILE_END` | Sender → Receiver | Empty (`b""`); triggers SHA-256 verification and optional ZIP extraction |
| `5` | `FT_BATCH_END` | Sender → Receiver | Empty (`b""`); closes batch |
| `6` | `FT_ACK` | Receiver → Sender | JSON `{ok, saved_count, total_bytes, mbps, elapsed_s, error}` (or `{ok: true, pong: true, ...}` for `FT_PING`) |
| `7` | `FT_PROGRESS` | Receiver → Sender | JSON `{active, stage, file, received_bytes, total_bytes, remaining_bytes, percent, mbps, eta_s, files_done, total_files, peer, mode, synced}` |
| `8` | `FT_PING` | Sender/Probe → Receiver | Empty (`b""`); lightweight reachability / peer-info check without modifying transfer state or history |
| `9` | `FT_CHAT` | Sender → Receiver(s) | JSON `{id, sender_name, text, ts, mode}`; 1-to-1 or multi-device LAN/Wi-Fi chat message acknowledged via `FT_ACK` |

---

## 3. Local Browser UI HTTP API (`http://127.0.0.1:8446`)

| Endpoint | Method | Purpose |
|---|---|---|
| `/` | `GET` | Serves offline `web/lanshare.html` |
| `/static/lanshare.css` | `GET` | Serves offline `web/lanshare.css` |
| `/favicon.ico` | `GET` | Serves locally generated PNG window icon (`200 OK`) |
| `/.well-known/appspecific/com.chrome.devtools.json` | `GET` | Returns `{}` cleanly for Chromium/Edge DevTools |
| `/local/lanshare/status` | `GET` | Returns `ui_version`, `role`, `is_admin`, `ip`, `mode_ip`, `ip_missing`, `selected_mode`, `network`, `network_alert`, `receiver_running`, `rx_progress`, `tx_progress`, `history`, `messages` |
| `/local/lanshare/discover?mode=lan\|wifi\|all` | `GET` | Runs bound UDP `:37021` + ARP TCP `FT_PING` peer discovery scoped to the selected transport |
| `/local/lanshare/mode` | `POST` | Sets active transport mode (`{"mode": "lan" \| "wifi"}`) |
| `/local/lanshare/role` | `POST` | Switches node role (`{"role": "both" \| "server" \| "client"}`) and auto-starts receiver for `both`/`server` |
| `/local/lanshare/network/refresh` | `POST` | Forces fresh `list_adapters(use_cache=False)` adapter scan |
| `/local/lanshare/test-peer` | `POST` | Validates IPv4 & local interface readiness; sends `FT_PING` probe to measure TCP latency and receiver readiness |
| `/local/lanshare/send` | `POST` | Validates target IP(s) (`target_ip` / `targets`), path, and active mode link; starts parallel `send_path_multi()` |
| `/local/lanshare/chat/send`, `/local/lanshare/chat/clear` | `POST` | Sends a `FT_CHAT` message to 1 or multiple devices (`send_chat_message`) or clears chat history |
| `/local/lanshare/receiver/toggle` | `POST` | Starts or stops `LanShareReceiver` |
| `/local/lanshare/pick-file`, `/local/lanshare/pick-folder` | `POST` | Top-most native Windows file/folder picker dialogs |
| `/local/lanshare/save-dir`, `/local/lanshare/open-save` | `POST` | Updates or opens the received-files folder in foreground Windows Explorer (`_open_folder_windows`) |
| `/local/lanshare/netsetup` | `POST` | Runs `analyze`, `wizard`, `set`, `firewall`, `revert`, or `test` (with UAC self-elevation when needed) |
