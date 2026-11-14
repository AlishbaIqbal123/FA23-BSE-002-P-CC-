"""End-to-end tests for Port 7676 standardization and folder-based rendering."""

from __future__ import annotations

import json
import subprocess
import zipfile
from pathlib import Path

import pytest

from client.net.transport import Transport, inspect_folder, package_folder_bundle
from common.messages import JobSpec
from common.paths import CREATE_NO_WINDOW, DEFAULT_DISCOVERY_PORT, DEFAULT_PORT
from server.capabilities import find_ffmpeg
from server.engines.ffmpeg_engine import prepare_folder_input
from tests.test_e2e import Harness
from tools.make_sample_media import make_clip

FFMPEG = find_ffmpeg()
pytestmark = pytest.mark.skipif(
    not FFMPEG, reason="ffmpeg is required for folder rendering tests"
)


def _generate_png_frames(folder: Path, count: int = 6) -> None:
    """Generate synthetic PNG frames using ffmpeg lavfi testsrc."""
    folder.mkdir(parents=True, exist_ok=True)
    cmd = [
        FFMPEG, "-y", "-f", "lavfi",
        "-i", f"testsrc=size=160x120:rate=10:duration={count / 10.0}",
        str(folder / "frame_%04d.png"),
    ]
    subprocess.run(cmd, check=True, capture_output=True, creationflags=CREATE_NO_WINDOW)


def test_default_ports_are_7676_and_7677():
    assert DEFAULT_PORT == 7676
    assert DEFAULT_DISCOVERY_PORT == 7677


def test_inspect_and_package_image_sequence(tmp_path: Path):
    seq_dir = tmp_path / "my_frames"
    _generate_png_frames(seq_dir, count=5)

    info = inspect_folder(seq_dir)
    assert info["mode"] == "sequence"
    assert info["count"] == 5
    assert info["ext"] == ".png"

    bundle = package_folder_bundle(seq_dir)
    try:
        assert bundle.exists()
        with zipfile.ZipFile(bundle, "r") as zf:
            names = set(zf.namelist())
            assert "rdo_manifest.json" in names
            manifest = json.loads(zf.read("rdo_manifest.json").decode("utf-8"))
            assert manifest["mode"] == "sequence"
            assert manifest["count"] == 5
            assert len(manifest["files"]) == 5
    finally:
        bundle.unlink(missing_ok=True)


def test_prepare_folder_input_sequence(tmp_path: Path):
    seq_dir = tmp_path / "seq"
    _generate_png_frames(seq_dir, count=4)
    concat_path, duration, _dims, is_seq = prepare_folder_input(FFMPEG, None, seq_dir, frame_rate=20.0)
    assert concat_path.exists()
    assert is_seq is True
    assert abs(duration - (4 / 20.0)) < 1e-6


def test_e2e_folder_image_sequence_render(tmp_path: Path):
    seq_dir = tmp_path / "render_frames"
    _generate_png_frames(seq_dir, count=6)
    bundle = package_folder_bundle(seq_dir)

    h = Harness(tmp_path)
    client = h.client()
    try:
        up = client.upload(bundle)
        spec = JobSpec(
            job_type="transcode",
            input_type="folder",
            frame_rate=12.0,
            video_codec="libx264",
            preset="ultrafast",
            audio_codec="none",
            output_name="frames_out.mp4",
        )
        ack = client.submit(spec, asset_id=up.asset_id)
        ftype, res = client.await_result()
        assert res["status"] == "ok", f"Job failed: {res.get('error')} | {res.get('stderr_tail')}"

        out_file = tmp_path / "frames_out.mp4"
        dl = client.download(ack["job_id"], out_file)
        assert dl.verified is True
        assert out_file.exists()
        assert out_file.stat().st_size > 1000
    finally:
        client.close()
        h.stop()
        bundle.unlink(missing_ok=True)


def test_e2e_folder_multi_clip_concat_render(tmp_path: Path):
    clips_dir = tmp_path / "clips_project"
    clips_dir.mkdir(parents=True, exist_ok=True)
    c1 = make_clip(FFMPEG, "360p", 1, 15, clips_dir)
    c1.rename(clips_dir / "clip_01.mp4")
    c2 = make_clip(FFMPEG, "360p", 1, 15, clips_dir)
    c2.rename(clips_dir / "clip_02.mp4")

    info = inspect_folder(clips_dir)
    assert info["mode"] == "clips"
    assert info["count"] == 2

    bundle = package_folder_bundle(clips_dir)
    h = Harness(tmp_path)
    client = h.client()
    try:
        up = client.upload(bundle)
        spec = JobSpec(
            job_type="transcode",
            input_type="folder",
            video_codec="libx264",
            preset="ultrafast",
            audio_codec="aac",
            output_name="merged_out.mp4",
        )
        ack = client.submit(spec, asset_id=up.asset_id)
        ftype, res = client.await_result()
        assert res["status"] == "ok", f"Job failed: {res.get('error')} | {res.get('stderr_tail')}"

        out_file = tmp_path / "merged_out.mp4"
        dl = client.download(ack["job_id"], out_file)
        assert dl.verified is True
        assert out_file.exists()
        assert out_file.stat().st_size > 2000
    finally:
        client.close()
        h.stop()
        bundle.unlink(missing_ok=True)
