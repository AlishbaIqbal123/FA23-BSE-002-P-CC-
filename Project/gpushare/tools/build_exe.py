r"""Build shareable Windows executables into gpushare/dist/GPUshare/.

    python tools/build_exe.py

Produces:
  GPUshare-NetSetup.exe   (asks for Administrator; run on BOTH machines)
  GPUshare-Server.exe     (GPU machine)
  GPUshare-Client.exe     (laptop)
  README.txt + .bat launchers (double-click friendly: window stays open)
"""

from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
DIST = ROOT / "dist" / "GPUshare"
WORK = ROOT / "build"

APPS = [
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
    if name == "GPUshare-LANShare":
        cmd += ["--hidden-import", "tools.netsetup"]
    if admin:
        cmd.append("--uac-admin")
    cmd.append(str(ROOT / script))
    print("\n=== building", name)
    subprocess.run(cmd, check=True, cwd=ROOT)


README = """GPUshare - Portable Windows Build (All-in-One Browser UI Executables, No .bat Files Needed)

Copy this whole folder to BOTH computers (no Python needed on either machine).

1. Direct File / Folder Transfer & Network LAN Setup (All-in-One Browser App):
   Double-click  GPUshare-LANShare.exe  on BOTH computers.
   - Use the top role selector in the browser UI to switch between Dual Mode, Server (Receiver), or Client (Sender).
   - Open the "Network & LAN Setup" tab inside the browser UI to configure direct Ethernet LAN IPs
     (192.168.50.1 / 192.168.50.2), open Windows Firewall rules, test the link, or revert to DHCP
     (Windows will prompt for Administrator UAC automatically when applying changes).
   - Switch seamlessly between "Through Direct LAN (Ethernet)" and "Through Same Wi-Fi".

2. GPU CNN Training & Image Matching:
   - GPU PC : double-click  GPUshare-Server.exe  (opens Server Dashboard, shows 6-digit Pairing Code)
   - Laptop : double-click  GPUshare-Client.exe  (auto-discovers Server, pairs, trains & matches images)

Note: Windows SmartScreen may warn about an unsigned exe -> More info -> Run anyway.
"""


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", help="Build only a single named target (e.g. GPUshare-LANShare)")
    args = ap.parse_args()

    if args.only:
        DIST.mkdir(parents=True, exist_ok=True)
        targets = [a for a in APPS if a[0] == args.only]
        if not targets:
            raise SystemExit(f"Unknown target: {args.only}")
        for name, script, admin, console, extra_ex in targets:
            build(name, script, admin, console, extra_ex)
        (DIST / "README.txt").write_text(README, encoding="utf-8")
        print("\nUpdated:", DIST / f"{args.only}.exe")
        return 0

    if DIST.exists():
        shutil.rmtree(DIST)
    DIST.mkdir(parents=True)
    for name, script, admin, console, extra_ex in APPS:
        build(name, script, admin, console, extra_ex)
    (DIST / "README.txt").write_text(README, encoding="utf-8")
    archive = shutil.make_archive(str(ROOT / "dist" / "GPUshare-portable"), "zip", DIST.parent, DIST.name)
    print("\nDone:", DIST, "\nZip :", archive)
    return 0


if __name__ == "__main__":
    sys.exit(main())
