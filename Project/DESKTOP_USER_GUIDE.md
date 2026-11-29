# GPUshare — Desktop User Guide

A step-by-step guide to running **GPUshare** across two Windows computers connected by a **direct Ethernet cable** or the **same Wi-Fi network**, with **no command line required** when using the portable build (`gpushare/dist/GPUshare/`).

---

## 1. Network Setup (Ethernet Cable First, Wi-Fi Fallback)

### Option A: Direct Ethernet Cable (Fastest, Works Offline)
1. Plug an Ethernet cable directly between the **Server PC** and **Client Laptop**.
2. Copy `gpushare/dist/GPUshare/` to both machines.
3. On the **Server PC**, double-click **`1-Setup-Network-SERVER.bat`** and accept the Administrator prompt.
   - Assigns `192.168.50.1/24` with **no default gateway** and `metric=500` so your Wi-Fi stays working.
   - Opens firewall ports `TCP 7575`, `UDP 37020`, `TCP 9443`, `UDP 37021`, and Ping.
4. On the **Client Laptop**, double-click **`1-Setup-Network-CLIENT.bat`** and accept the Administrator prompt.
   - Assigns `192.168.50.2/24`, opens firewall ports, and verifies connectivity to `192.168.50.1`.
5. *(When finished with the project, run **`Undo-Network-Change.bat`** to restore automatic DHCP IP settings.)*

### Option B: Same Wi-Fi Network (No Cable Required)
- Connect both PCs to the same Wi-Fi router or phone hotspot (Windows network profile set to **Private**). Skip step 1 above and proceed directly to starting Server and Client.

---

## 2. Starting Server & Client

1. **On the Server PC (GPU / Compute Node):** Double-click **`2-Start-Server.bat`** (`GPUshare-Server.exe`).
   - Your browser opens **`http://127.0.0.1:8444`**.
   - Note your **LAN Address** (e.g., `192.168.50.1`) and your **6-Digit Pairing Code**.
2. **On the Client Laptop (Dataset Owner):** Double-click **`3-Start-Client.bat`** (`GPUshare-Client.exe`).
   - Your browser opens **`http://127.0.0.1:8445`**.

---

## 3. Step-by-Step Client Workflow (Pages 1–7)

1. **`1. Connect & Pair`**: Click **Scan LAN (UDP 37020)**, select your Server, enter the **6-Digit Pairing Code** shown on the Server Dashboard, and click **Connect & Pair**.
2. **`2. Dataset (images/)`**: Click **Browse Folder...** (or type the path) and pick your dataset folder:
   - *Labeled datasets:* organize images in subfolders per class (`images/cats/*.jpg`, `images/dogs/*.jpg`).
   - *Unlabeled datasets:* put all images directly inside one folder (`images/*.jpg`).
   - Click **Scan Folder** to inspect image count, total size, mode, and class breakdown, then click **Upload Dataset to Server**.
3. **`4. Transfer` (Automatic during upload)**: Displays a live progress ring, stage chips (*Scan & hash → Send chunks → Server verify → Ready to train*), Sent/Remaining MB, Transfer Speed (`MB/s` and `Mb/s`), and ETA. On the Server Dashboard, **Incoming Dataset Transfer** mirrors the same progress ring in real time.
4. **`3. Configure CNN`**: Choose Model Architecture (`ResNet-18`, `MobileNetV3-Small`, `EfficientNet-B0`, `ResNet-50`, `ViT-Tiny/16`), Epochs, Batch Size (`Auto` adapts to 4 GB / 8 GB VRAM), Learning Rate, Image Size, and Mixed Precision (`AMP FP16`), then click **Start Remote Training**.
5. **`5. Live Monitor`**: Training runs **100% on the Server** (`0%` Client CPU/GPU load). Watch:
   - Big progress bar + state badge + KPI tiles (Epoch, Images Trained, Speed `img/s`, Loss, Val Accuracy, ETA, Server GPU %).
   - **Neural Network Activity Canvas**: animated flow from image input → 12 feature groups → output class neurons with live weights and class probabilities. *(Mirrored on the Server UI's **3. Live Monitor** tab.)*
   - Live batch loss chart, epoch validation accuracy chart, and Pause / Resume / Cancel buttons.
6. **`6. Results & Report`**: Opens automatically when training completes (or pick any finished job from the dropdown and click **Refresh**).
   - View **Test Accuracy**, **Top-5 Accuracy**, **Macro F1**, and **Backend**.
   - Click **Download Model & PDF Report** (saves all files into `results/<job_id>/`), **Open PDF Report** (`report.pdf`), or **Open Results Folder**, or use direct links (`View report.pdf`, `Download model`, `Download package.zip`) and inline `curves.png` / `confusion.png` previews.
7. **`7. Query Image Match`**: Pick any query image, adjust cosine threshold `τ`, and click **Find Matching Images** to see the predicted class/confidence, total matched count, and tier breakdown (`exact`, `near_duplicate`, `same_class_strong`, `same_class_weak`) with thumbnail cards. You can also click **Run CPU vs GPU Speedup Probe** to benchmark server speed.

---

## 4. Discreet Corner Tool: Remote File / Video Compression Offload

On **both** the Client (`:8445`) and Server (`:8444`) Web UIs, there is a subtle, semi-transparent gear button (`⚙`) in the **bottom-right corner**:
- **Client side:** Click it to open **Remote File / Video Compression Offload**. Select any file or video (`.mp4`, `.mov`, `.mkv`, `.avi`, `.txt`, `.zip`, etc.), choose a compression mode (`Auto`, `Video Transcode FFmpeg H.264 CRF 28`, `ZIP Deflate-9`, or `ZIP LZMA`), and click **Send, Compress & Download Back**. The compressed file downloads into `results/compressed/` with SHA-256 verification and displays size savings (`%`).
- **Server side:** Click the corner gear icon to open **Server Compression & Offload Monitor**, showing active engine (`FFmpeg H.264 + ZIP` or `ZIP Deflate / LZMA`), compression history table, and **Open Compressed Storage Folder**.

---

## 5. LANShare (Direct File, Video & Folder Transfer)

Both sides share the single `GPUshare-LANShare.exe` executable with dedicated launchers (`TCP :9443`, `UDP :37021`):
- **Receiver / Server PC:** Double-click **`4-LANShare-Server.bat`** (`GPUshare-LANShare.exe --role server`, opens `http://127.0.0.1:8446` directly in **Receive Mode** and starts listening).
- **Sender / Client PC:** Double-click **`5-LANShare-Client.bat`** (`GPUshare-LANShare.exe --role client`, opens `http://127.0.0.1:8447` directly in **Send Mode**), scans the LAN, picks any file/video/folder, and transfers with optional `.zip` compression.

---

## 6. Legacy PyQt6 Remote Video/Compute Prototype

The repository root (`Launch_Server.bat`, `Launch_Client.bat`, `Launch_Hub.bat`) contains the earlier PyQt6 desktop utility for Clipchamp watch-folder auto-offload over raw TCP `:7575` (`DESKTOP` / `desktop_hub.py`). Most users should use **GPUshare** in `gpushare/dist/GPUshare/` documented above.
