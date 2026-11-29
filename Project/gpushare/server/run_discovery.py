"""Phase-1 server entry: advertises the server on the LAN and prints pairing info.

    python server/run_discovery.py [--port 8443]

The FastAPI gateway arrives in Phase 2; this already makes the machine
discoverable and generates its TLS identity + 6-digit pairing code.
"""

from __future__ import annotations

import argparse
import logging
import socket
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from shared import constants as C  # noqa: E402
from shared.discovery import DiscoveryResponder  # noqa: E402
from shared.netinfo import primary_lan_ip  # noqa: E402
from shared.schemas import ServerAnnouncement  # noqa: E402
from shared.security import ensure_self_signed_cert, new_pairing_code, spki_sha256  # noqa: E402


def gpu_info() -> tuple[str, int, bool]:
    try:
        import torch  # type: ignore
        if torch.cuda.is_available():
            p = torch.cuda.get_device_properties(0)
            return p.name, int(p.total_memory // (1024 * 1024)), True
    except Exception:  # noqa: BLE001
        pass
    return "", 0, False


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=C.API_PORT)
    base = Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else ROOT / "server"
    ap.add_argument("--data", type=Path, default=base / "data")
    args = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")

    host = socket.gethostname()
    ip = primary_lan_ip()
    cert, _ = ensure_self_signed_cert(args.data / "tls", host, [ip, "127.0.0.1"])
    fp = spki_sha256(cert)
    code = new_pairing_code()
    gpu, vram, cuda = gpu_info()

    def announce(_peer: str) -> ServerAnnouncement:
        return ServerAnnouncement(server_id=fp[:16], hostname=host, ip=primary_lan_ip(),
                                  api_port=args.port, spki_sha256=fp,
                                  gpu_name=gpu, vram_mb=vram, cuda=cuda)

    resp = DiscoveryResponder(announce)
    resp.start()
    print(f"\nGPUshare server '{host}'  ip={ip}  api_port={args.port}")
    print(f"GPU: {gpu or 'none (CPU only)'}  VRAM: {vram} MB")
    print(f"TLS SPKI sha256: {fp}")
    print(f"PAIRING CODE: {code}\nCtrl+C to stop.\n")
    try:
        while True:
            time.sleep(1)
    except KeyboardInterrupt:
        resp.stop()
    return 0


if __name__ == "__main__":
    sys.exit(main())
