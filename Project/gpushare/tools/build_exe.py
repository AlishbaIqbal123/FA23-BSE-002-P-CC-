r"""Build shareable Windows executables into gpushare/dist/GPUshare/.

    python tools/build_exe.py

Produces:
  GPUshare-NetSetup.exe   (asks for Administrator; run on BOTH machines)
  GPUshare-Server.exe     (GPU machine)
  GPUshare-Client.exe     (laptop)
  README.txt + .bat launchers (double-click friendly: window stays open)
"""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DIST = ROOT / "dist" / "GPUshare"
WORK = ROOT / "build"

APPS = [
    ("GPUshare-NetSetup", "tools/netsetup.py", True, True, ["matplotlib", "fastapi", "uvicorn"]),
    ("GPUshare-Server", "server/web_app.py", False, False, []),
    ("GPUshare-Client", "client/web_app.py", False, False, ["matplotlib"]),
    ("GPUshare-LANShare", "lanshare/web_app.py", False, False, ["matplotlib"]),
]
EXCLUDES = ["tkinter", "scipy", "pandas", "PySide6", "PyQt6", "PyQt5", "IPython", "pygame"]
UVICORN_HIDDEN = [
    "uvicorn.logging",
    "uvicorn.loops.auto",
    "uvicorn.loops.asyncio",
    "uvicorn.protocols.http.auto",
    "uvicorn.protocols.http.h11_impl",
    "uvicorn.protocols.websockets.auto",
    "uvicorn.protocols.websockets.websockets_impl",
    "uvicorn.lifespan.on",
]


def build(name: str, script: str, admin: bool, console: bool, extra_excludes: list[str]) -> None:
    cmd = [sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean", "--onefile",
           "--console" if console else "--windowed",
           "--name", name, "--distpath", str(DIST), "--workpath", str(WORK / name),
           "--specpath", str(WORK), "--paths", str(ROOT)]
    for m in EXCLUDES + extra_excludes:
        cmd += ["--exclude-module", m]
    if name in ("GPUshare-Server", "GPUshare-Client", "GPUshare-LANShare"):
        cmd += ["--add-data", f"{ROOT / 'web'};web"]
        for h in UVICORN_HIDDEN:
            cmd += ["--hidden-import", h]
    if admin:
        cmd.append("--uac-admin")
    cmd.append(str(ROOT / script))
    print("\n=== building", name)
    subprocess.run(cmd, check=True, cwd=ROOT)


BAT = {
    "1-Setup-Network-SERVER.bat": 'GPUshare-NetSetup.exe wizard --role server\r\npause\r\n',
    "1-Setup-Network-CLIENT.bat": 'GPUshare-NetSetup.exe wizard --role client\r\npause\r\n',
    "2-Start-Server.bat": 'start "" GPUshare-Server.exe\r\n',
    "3-Start-Client.bat": 'start "" GPUshare-Client.exe\r\n',
    "4-LANShare-Server.bat": 'start "" GPUshare-LANShare.exe --role server\r\n',
    "5-LANShare-Client.bat": 'start "" GPUshare-LANShare.exe --role client\r\n',
    "Analyze-Network.bat": 'GPUshare-NetSetup.exe analyze\r\npause\r\n',
    "Undo-Network-Change.bat": 'GPUshare-NetSetup.exe revert\r\npause\r\n',
}

README = """GPUshare - Portable Windows Build (Full GUI + Training + Image Matching + LANShare)

Copy this whole folder to BOTH computers (no Python needed on either machine).

1. Connect the Ethernet cable between the two PCs (or connect both to the same Wi-Fi).
2. GPU PC : double-click  1-Setup-Network-SERVER.bat   (accept the Administrator prompt)
   Laptop : double-click  1-Setup-Network-CLIENT.bat
   (sets 192.168.50.1 / 192.168.50.2, opens TCP 7575 + UDP 37020 for LocalSubnet, tests the link;
    Wi-Fi/internet keeps working)
3. GPU PC : double-click  2-Start-Server.bat    (opens Server Dashboard, shows 6-digit Pairing Code)
4. Laptop : double-click  3-Start-Client.bat    (auto-discovers Server, pair with code, upload images/ folder,
                                                 train CNN on Server, view live graphs, download PDF report
                                                 & model, match query images, run benchmarks)
5. Direct File/Folder/Video Transfer (LANShare — uses single shared GPUshare-LANShare.exe):
   Server/Receiver PC : double-click  4-LANShare-Server.bat  (opens directly in Receive Mode on :8446)
   Client/Sender PC   : double-click  5-LANShare-Client.bat  (opens directly in Send Mode on :8447)
6. Discreet Corner Tool: click the subtle gear icon in the bottom-right corner of Client or Server UI
   for Remote File / Video Compression Offload (FFmpeg H.264 / ZIP + SHA-256 verification).

Other: Analyze-Network.bat shows adapters; Undo-Network-Change.bat restores old settings.
Custom IPs: GPUshare-NetSetup.exe set --adapter "Ethernet" --ip 10.9.0.5 --prefix 24

Note: Windows SmartScreen may warn about an unsigned exe -> More info -> Run anyway.
"""


def main() -> int:
    if DIST.exists():
        shutil.rmtree(DIST)
    DIST.mkdir(parents=True)
    for name, script, admin, console, extra_ex in APPS:
        build(name, script, admin, console, extra_ex)
    for fn, body in BAT.items():
        (DIST / fn).write_bytes(body.encode())
    (DIST / "README.txt").write_text(README, encoding="utf-8")
    archive = shutil.make_archive(str(ROOT / "dist" / "GPUshare-portable"), "zip", DIST.parent, DIST.name)
    print("\nDone:", DIST, "\nZip :", archive)
    return 0


if __name__ == "__main__":
    sys.exit(main())
