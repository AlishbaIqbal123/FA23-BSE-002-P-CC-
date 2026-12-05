"""Phase-1 client entry: find GPUshare servers on the wired LAN.

    python client/find_servers.py [--timeout 3] [--target 192.168.50.1]
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from shared.discovery import discover  # noqa: E402


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--timeout", type=float, default=3.0)
    ap.add_argument("--target", action="append", help="unicast/broadcast address to probe (repeatable)")
    a = ap.parse_args()
    found = discover(timeout=a.timeout, targets=a.target)
    if not found:
        print("No GPUshare server found. Check: cable, `python tools/netsetup.py test`, "
              "server firewall (`netsetup.py firewall --role server`).")
        return 1
    for f in found:
        gpu = f"{f.gpu_name} {f.vram_mb} MB" if f.cuda else "CPU only"
        print(f"{f.hostname:20} {f.ip}:{f.api_port}  {gpu}  spki={f.spki_sha256[:16]}...")
    return 0


if __name__ == "__main__":
    sys.exit(main())
