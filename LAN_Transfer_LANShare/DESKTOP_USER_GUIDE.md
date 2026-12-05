# LANShare — Desktop User Guide

A simple guide to transferring files, videos, and folders between two Windows PCs over a **Direct Ethernet Cable** or the **Same Wi-Fi Network** using the single **`LANShare.exe`** application.

---

## 1. Starting LANShare

1. Copy **`LANShare.exe`** (from `LAN_Transfer_LANShare/dist/LANShare/`) to **both** computers (no Python and no `.bat` files needed).
2. Double-click **`LANShare.exe`** on both computers.
   - The browser-style LANShare window opens automatically in **Light Mode** (`http://127.0.0.1:8446`); click **`Dark Mode` / `Light Mode`** at the top right anytime to switch themes.
   - Use the **Role Selector** at the top-left of the tab bar to choose:
     - **Dual Mode (Send & Receive)** *(default)* — can both send and receive at any time.
     - **Server / Receiver** — jumps directly to **Receive Mode** and listens for incoming transfers.
     - **Client / Sender** — jumps directly to **Send & Discover**.

---

## 2. Setting Up Your Connection (Same Wi-Fi or Direct LAN)

### Option A: Through Same Wi-Fi
1. Connect both PCs to the **same Wi-Fi router or mobile hotspot**.
2. Click **Through Same Wi-Fi** (in the bookmarks bar or mode cards).
3. **Important (first time on Windows):** Windows sets new Wi-Fi networks to **Public** by default, which can block peer discovery (`UDP :37021`). On **each** PC, open **`Network & LAN Setup`** and click **`Open Firewall Ports Only`** (accept the UAC prompt) so both PCs discover each other automatically.
4. On the Receiver PC, confirm **`● Receiver Listening :9443`** is green in the top-right corner and note the Wi-Fi IP shown.

### Option B: Through Direct LAN (Ethernet Cable — Built-In Setup)
1. Plug an Ethernet cable directly between the two PCs.
2. Open the **`Network & LAN Setup`** tab in the browser UI:
   - On the **Server / Receiver PC**, click **`Setup This PC as Server (192.168.50.1 + Firewall)`** and accept the Windows UAC prompt.
   - On the **Client / Sender PC**, click **`Setup This PC as Client (192.168.50.2 + Firewall)`** and accept the Windows UAC prompt.
   - *(Static direct-cable IPs use `gateway=none` and `metric=500`, so your Wi-Fi internet keeps working.)*
3. Click **Through Direct LAN (Ethernet)** to activate the wired path.
4. *(When finished with the cable setup, click **`Undo / Revert to DHCP`** in the **`Network & LAN Setup`** tab to restore your original adapter settings.)*

---

## 3. Sending & Receiving Files / Folders

1. On the **Receiver PC**, verify the top-right status pill shows **`● Receiver Listening :9443`** and set your preferred **Save Destination Folder** on the **Receive Mode** tab (click **Open Save Folder** anytime to view received files in Windows Explorer).
2. On the **Sender PC** (**`Send & Discover`** tab):
   - Click **Scan Network** (or click a discovered peer bookmark in the bookmarks bar), or type the Receiver IP manually and click **Test Connection**.
   - Click **Browse File...** or **Browse Folder...** to choose what to send.
   - Optionally check **Compress Folder Stream (.zip before transfer)** for many small files.
   - Click **Start Transfer**.
3. **Synced Live Progress:** Both the Sender and Receiver display identical real-time progress rings, percentages (`%`), `MB/s` speeds, ETA, pipeline stages (*Connect → Transfer → Verify SHA-256 → Complete*), and live throughput graphs.
4. **Notifications:** If an IP is missing/invalid, the LAN cable is unplugged, or Wi-Fi is disconnected, an InfoBar alert and toast notification appear with a quick button to switch modes or open **Network & LAN Setup**.
5. **History & Transfers Flyout:** View all completed/failed transfers under **`Downloads & History`** or click **Transfers** in the top-right toolbar.
