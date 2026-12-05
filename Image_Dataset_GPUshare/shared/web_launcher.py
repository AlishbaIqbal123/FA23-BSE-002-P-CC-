"""Offline HTML/CSS/JS asset locator and standalone Edge/Chrome app-mode launcher."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import webbrowser
from pathlib import Path


def web_dir() -> Path:
    if getattr(sys, "frozen", False) and hasattr(sys, "_MEIPASS"):
        return Path(sys._MEIPASS) / "web"  # type: ignore[attr-defined]
    return Path(__file__).resolve().parent.parent / "web"


def open_app_window(url: str) -> None:
    """Open URL in Edge/Chrome app mode (frameless desktop window) or default browser."""
    if os.name == "nt":
        candidates = [
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files\Google\Chrome\Application\chrome.exe",
            shutil.which("msedge"),
            shutil.which("chrome"),
        ]
        for exe in candidates:
            if exe and Path(exe).exists():
                try:
                    subprocess.Popen([str(exe), f"--app={url}", "--window-size=1200,820"])
                    return
                except OSError:
                    pass
    webbrowser.open(url)
