"""Server-side file and video compression utility for GPUshare remote offload."""
from __future__ import annotations

import hashlib
import shutil
import subprocess
import zipfile
from pathlib import Path

VIDEO_EXTS = {".mp4", ".mov", ".mkv", ".avi", ".webm", ".m4v", ".flv", ".wmv"}


def has_ffmpeg() -> bool:
    return shutil.which("ffmpeg") is not None


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def compress_file(src_path: Path, out_dir: Path, mode: str = "auto") -> dict:
    """Compress a file or video on the server and return metadata + output path."""
    out_dir.mkdir(parents=True, exist_ok=True)
    original_bytes = src_path.stat().st_size
    is_video = src_path.suffix.lower() in VIDEO_EXTS
    out_path: Path | None = None
    method = ""

    if mode in ("auto", "video") and is_video and has_ffmpeg():
        candidate = out_dir / f"{src_path.stem}_compressed.mp4"
        for a_args in (["-c:a", "aac", "-strict", "-2", "-b:a", "128k"], ["-c:a", "libvo_aacenc", "-b:a", "128k"]):
            proc = subprocess.run(
                [
                    "ffmpeg", "-y", "-i", str(src_path),
                    "-c:v", "libx264", "-crf", "28", "-preset", "fast",
                    "-pix_fmt", "yuv420p", *a_args, str(candidate),
                ],
                capture_output=True,
                timeout=600,
                check=False,
            )
            if proc.returncode == 0 and candidate.exists() and candidate.stat().st_size > 0:
                out_path = candidate
                method = "ffmpeg-h264-crf28"
                break

    if out_path is None:
        use_lzma = mode == "max"
        comp_type = zipfile.ZIP_LZMA if use_lzma else zipfile.ZIP_DEFLATED
        method = "zip-lzma" if use_lzma else "zip-deflate9"
        out_path = out_dir / f"{src_path.stem}_compressed.zip"
        kwargs = {"compression": comp_type}
        if not use_lzma:
            kwargs["compresslevel"] = 9
        with zipfile.ZipFile(out_path, "w", **kwargs) as zf:
            zf.write(src_path, arcname=src_path.name)

    compressed_bytes = out_path.stat().st_size
    reduction_pct = round((1.0 - (compressed_bytes / max(1, original_bytes))) * 100.0, 2)
    return {
        "out_path": out_path,
        "out_name": out_path.name,
        "original_bytes": original_bytes,
        "compressed_bytes": compressed_bytes,
        "reduction_pct": reduction_pct,
        "sha256": sha256_file(out_path),
        "method": method,
    }
