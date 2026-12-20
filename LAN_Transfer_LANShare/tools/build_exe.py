r"""Build standalone single-executable LANShare.exe into lanshare/dist/LANShare/.

    python tools/build_exe.py

Produces:
  LANShare.exe   (all-in-one browser UI + TCP/UDP transfer + built-in UAC network setup)
  README.txt
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DIST = ROOT / "dist" / "LANShare"
WORK = ROOT / "build"

EXCLUDES = [
    "tkinter", "scipy", "pandas", "numpy", "PySide6", "PyQt6", "PyQt5",
    "IPython", "pygame", "matplotlib", "torch", "torchvision", "cv2",
]
FLASK_HIDDEN = [
    "flask",
    "werkzeug",
    "werkzeug.serving",
    "jinja2",
    "markupsafe",
    "itsdangerous",
    "click",
    "waitress",
    "lanshare.cloud_room",
    "lanshare.neon_store",
    "lanshare.super_admin",
]

README = """LANShare - Portable Single-Executable Browser File & Folder Transfer

No Python installation and no extra .bat files are required.

1. Double-click  LANShare.exe  on BOTH Windows PCs.
2. In the browser window:
   - Use the top role selector to choose Dual Mode (Send & Receive), Server / Receiver, or Client / Sender.
   - Choose either "Through Direct LAN (Ethernet)" or "Through Same Wi-Fi".
   - If using a direct Ethernet cable between the two PCs, open the "Network & LAN Setup" tab and click
     "Setup This PC as Server (192.168.50.1 + Firewall)" on one PC and "Setup This PC as Client (192.168.50.2 + Firewall)"
     on the other (accept the Windows UAC prompt).
   - Select any file or folder and start transferring with live server-client synced progress and SHA-256 verification.

Note: Windows SmartScreen may warn about an unsigned exe -> More info -> Run anyway.
"""


def main() -> int:
    if DIST.exists():
        shutil.rmtree(DIST)
    DIST.mkdir(parents=True)

    cmd = [
        sys.executable, "-m", "PyInstaller",
        "--noconfirm", "--clean", "--onefile", "--windowed",
        "--name", "LANShare",
        "--distpath", str(DIST),
        "--workpath", str(WORK / "LANShare"),
        "--specpath", str(WORK),
        "--paths", str(ROOT),
        "--add-data", f"{ROOT / 'web'};web",
        "--hidden-import", "tools.netsetup",
    ]
    for m in EXCLUDES:
        cmd += ["--exclude-module", m]
    for h in FLASK_HIDDEN:
        cmd += ["--hidden-import", h]
    cmd.append(str(ROOT / "lanshare" / "web_app.py"))

    print("\n=== building LANShare.exe")
    subprocess.run(cmd, check=True, cwd=ROOT)
    (DIST / "README.txt").write_text(README, encoding="utf-8")
    print("\nDone:", DIST / "LANShare.exe")
    return 0


if __name__ == "__main__":
    sys.exit(main())
