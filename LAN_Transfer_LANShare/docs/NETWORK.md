# Network Setup, Port Map & Troubleshooting — LANShare

**LANShare** supports **two explicit connection paths** without internet access:
1. **Through Direct LAN (Ethernet Cable)** — static `192.168.50.1/24` ↔ `192.168.50.2/24` link configured directly from the browser UI.
2. **Through Same Wi-Fi** — standard router or mobile hotspot Wi-Fi subnet.

Adapters are detected in-process via `psutil` (`shared/netinfo.py`). Virtual and pseudo-adapters (`VMware`, `VirtualBox`, `Hyper-V`, `vEthernet`, `WSL`, `Loopback`, `Tailscale`, `ZeroTier`, `Docker`, `Bluetooth`, `*` Wi-Fi Direct / Hosted Network) are strictly filtered out, and Direct LAN requires `kind == "ethernet"`.

---

## 1. Port Map

| Service | Protocol / Port | Scope | Notes |
|---|---|---|---|
| **LANShare P2P Stream** | `TCP 9443` | LAN / Wi-Fi | Direct file/folder framing, `FT_PING` health/discovery, and bidirectional `FT_PROGRESS` sync |
| **LANShare Peer Discovery** | `UDP 37021` | LAN Broadcast + Unicast | Interface-bound `LANSHARE_DISCOVER_V1` / `LANSHARE_PEER_V1` |
| **LANShare Browser UI** | `TCP 8446` | `127.0.0.1` only | Local FastAPI UI (`--ui-port` configurable; `8447` if started with `--role client`) |

---

## 2. Opening Firewall for Same Wi-Fi & Direct LAN

Windows marks most Wi-Fi networks as **Public** on first connect, which blocks inbound **UDP `37021`** discovery packets even when **Start Receiver** is active:
1. On **both** PCs, open the **`Network & LAN Setup`** tab in `LANShare.exe`.
2. Click **`Open Firewall Ports Only`** (or run the full Server/Client Wizard for direct cable) and accept the Windows UAC prompt.
   - Adds inbound allow rules (`profile=any`, `remoteip=192.168.50.0/24,LocalSubnet`) for `LANShare TCP` (`9443`), `LANShare Discovery` (`37021`), and `LANShare Ping` (`icmpv4:8,any`).

---

## 3. Built-In Direct Ethernet Setup (Inside `LANShare.exe`)

When two PCs are connected directly by an Ethernet cable without a DHCP server:
1. Open the **`Network & LAN Setup`** tab in `LANShare.exe`.
2. Click **`Setup This PC as Server (192.168.50.1 + Firewall)`** on one machine and **`Setup This PC as Client (192.168.50.2 + Firewall)`** on the other, accepting the Windows Administrator UAC prompt.
3. `tools/netsetup.py` configures:
   - Static IP with `gateway=none` and `metric=500` so Wi-Fi internet routing is never disrupted.
   - Best-effort `Set-NetConnectionProfile -NetworkCategory Private`.
   - Windows Firewall inbound rules scoped to `192.168.50.0/24,LocalSubnet`.
   - Backup of original adapter settings in `.netsetup_backup.json` so **Undo / Revert to DHCP** restores DHCP cleanly.

---

## 4. Troubleshooting

| Symptom | Cause | Fix |
|---|---|---|
| InfoBar says **LAN Cable Not Connected** | Ethernet adapter link is down or unplugged | Plug in the cable or click **Switch to Same Wi-Fi** in the InfoBar |
| InfoBar shows `169.254.x.x` link-local IP | Direct Ethernet cable has no static IP or DHCP | Open **Network & LAN Setup** and run Server/Client wizard (`192.168.50.1` / `192.168.50.2`) |
| `Test Peer` says port `9443` refused | Receiver Mode is stopped on the target PC | Click **Start Receiver** (or switch role to **Dual Mode** / **Server**) on the peer |
| Wi-Fi discovery finds 0 peers | Windows Firewall blocking `UDP :37021` on **Public** profile or router AP isolation | Click **`Open Firewall Ports Only`** on **both** PCs in **Network & LAN Setup**, confirm Receiver Listening is green, or enter the Receiver IP directly |
