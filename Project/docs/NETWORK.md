# Network Setup, Port Map & Troubleshooting

**GPUshare** works across **two machines over a direct Ethernet cable** (no router or internet needed) OR **over any shared Wi-Fi / LAN network**. Virtual adapters (`VMware`, `VirtualBox`, `Hyper-V`, `WSL`, `Loopback`, `Tailscale`, `ZeroTier`, `Docker`, `Bluetooth`) are automatically ignored during adapter picking.

---

## 1. Port & Protocol Map

| Service | Protocol / Port | Scope | Notes |
|---|---|---|---|
| **GPUshare Server API** | `TCP 7575` | LAN (`ALLOWED_SUBNETS`) | SPKI-pinned HTTPS + WebSocket gateway (`server/api.py`) |
| **GPUshare Auto-Discovery** | `UDP 37020` | LAN Broadcast | `GPUSHARE_DISCOVER_V1` / `GPUSHARE_ANNOUNCE_V1` |
| **GPUshare Server Web UI** | `TCP 8444` | `127.0.0.1` only | Local Server Dashboard (`server/web_app.py`) |
| **GPUshare Client Web UI** | `TCP 8445` | `127.0.0.1` only | Local Client Studio (`client/web_app.py`) |
| **LANShare P2P Transfer** | `TCP 9443` | LAN | Direct binary file/folder streaming (`lanshare/engine.py`) |
| **LANShare Discovery** | `UDP 37021` | LAN Broadcast | `LANSHARE_DISCOVER_V1` / `LANSHARE_PEER_V1` |
| **LANShare Local UI** | `TCP 8446` / `8447` | `127.0.0.1` only | `4-LANShare-Server.bat` (`:8446`, `--role server`) & `5-LANShare-Client.bat` (`:8447`, `--role client`) |
| *Legacy RDO Daemon / Probe* | `TCP 7575`, `UDP 7576`, `TCP 7600` | LAN | Root PyQt6 prototype (`server/daemon.py`, `tools/probe_network.py`) |

---

## 2. Direct Ethernet Cable Setup (Default)

When two Windows PCs are joined directly by an Ethernet cable, there is no DHCP server. Run `tools/netsetup.py` (or `GPUshare-NetSetup.exe`) as **Administrator** on both machines:

```powershell
cd gpushare
python tools/netsetup.py analyze                # Inspect adapters and active link state
python tools/netsetup.py wizard --role server   # Sets 192.168.50.1/24 + firewall rules
python tools/netsetup.py wizard --role client   # Sets 192.168.50.2/24 + firewall + reachability test
python tools/netsetup.py revert                 # Restore previous IP / DHCP when done
```

Key design details in `netsetup.py`:
- Sets `gateway=none` and `metric=500` on the Ethernet interface so the wired link **never steals default internet/DNS routing** from Wi-Fi.
- Attempts to promote direct-cable Windows network profile from `Public` to `Private` (`Set-NetConnectionProfile`).
- Saves previous IP settings to `.netsetup_backup.json` so `revert` cleanly restores them.
- Creates Windows Firewall inbound rules scoped to `192.168.50.0/24,LocalSubnet`:
  - Server: `GPUshare API` (`TCP 7575`), `GPUshare Discovery` (`UDP 37020`), `LANShare TCP` (`TCP 9443`), `LANShare Discovery` (`UDP 37021`), `GPUshare Ping` (`ICMPv4`).
  - Client: `GPUshare Discovery Reply` (`UDP 37020`), `LANShare TCP` (`TCP 9443`), `LANShare Discovery` (`UDP 37021`), `GPUshare Ping` (`ICMPv4`).

---

## 3. Same Wi-Fi Fallback

If no Ethernet cable is plugged in, connect both machines to the same Wi-Fi network (router or mobile hotspot) with Windows network profile set to **Private**.
- Both machines fall inside `ALLOWED_SUBNETS` (`10.0.0.0/8`, `172.16.0.0/12`, `192.168.0.0/16`, `169.254.0.0/16`, `127.0.0.0/8`).
- Client clicks **Scan LAN (UDP 37020)** on page 1 (or enters the Server LAN IP displayed on `http://127.0.0.1:8444` directly) and pairs using the 6-digit code.

---

## 4. Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| Discovery shows 0 servers | Windows Firewall on Public profile, or university Wi-Fi client isolation | Set Wi-Fi/Ethernet profile to **Private**, re-run `1-Setup-Network-SERVER.bat`, or enter Server IP manually |
| `403 FORBIDDEN_SUBNET` | Client connected from non-private / unexpected IP | Connect via LAN / Ethernet / Wi-Fi inside `10.x`, `172.16-31.x`, `192.168.x`, or `169.254.x` |
| Connection picks VMware/WSL IP | Virtual adapter ranked ahead of physical adapter | `shared/netinfo.py` filters virtual adapters automatically (`VIRTUAL_ADAPTER_HINTS`); confirm in `netsetup.py analyze` |
| Ethernet cable disables internet | Static IP accidentally given a default gateway | Re-apply via `netsetup.py set --role ...` (`gateway=none`, `metric=500`) |
| `ffmpeg` H.264 fails on old build | Legacy FFmpeg (`N-55702-g920046a`) requires `-strict -2` or `libvo_aacenc` | Handled automatically in `gpushare/server/compress.py` (tries both AAC modes before ZIP fallback) |
