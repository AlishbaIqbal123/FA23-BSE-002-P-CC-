"""Vercel zero-config Flask entrypoint for LANShare."""

from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ.setdefault("LANSHARE_CLOUD", "1")

from lanshare.web_app import create_lanshare_ui_app

app = create_lanshare_ui_app(cloud_mode=True)
