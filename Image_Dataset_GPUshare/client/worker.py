"""Qt background worker isolating all network and disk I/O off the PySide6 GUI thread."""

from __future__ import annotations

import json
import socket
import ssl
import threading
import time
from pathlib import Path
from typing import Any

import httpx
from PySide6.QtCore import QObject, Signal, Slot

from shared.discovery import discover
from shared.schemas import JobConfig, Manifest
from client.transfer import build_manifest, upload_dataset


class ClientWorker(QObject):
    servers_found = Signal(list)
    paired = Signal(dict)
    manifest_progress = Signal(int, int)
    manifest_ready = Signal(object)
    transfer_progress = Signal(int, int, float)
    dataset_ready = Signal(dict)
    job_submitted = Signal(dict)
    telemetry_update = Signal(dict)
    artifacts_downloaded = Signal(str, dict)
    query_matched = Signal(dict)
    benchmark_done = Signal(dict)
    error = Signal(str, str)

    def __init__(self) -> None:
        super().__init__()
        self._base_url = ""
        self._token = ""
        self._http: httpx.Client | None = None
        self._monitor_stop = threading.Event()
        self._last_bytes = 0
        self._last_t = time.monotonic()

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._token}"} if self._token else {}

    @Slot(float)
    def do_discover(self, timeout: float = 2.5) -> None:
        try:
            found = discover(timeout=timeout)
            self.servers_found.emit([f.model_dump() for f in found])
        except Exception as exc:  # noqa: BLE001
            self.error.emit("Discovery", str(exc))

    @Slot(str, int, str, str)
    def do_pair(self, host: str, port: int, code: str, expected_spki: str) -> None:
        try:
            url = f"https://{host}:{port}"
            client = httpx.Client(base_url=url, verify=False, timeout=30.0)
            hs = client.get("/v1/handshake").json()
            if expected_spki and hs.get("cert_spki") and hs["cert_spki"] != expected_spki:
                raise RuntimeError(
                    f"SPKI fingerprint mismatch! Expected {expected_spki[:16]}..., got {hs['cert_spki'][:16]}..."
                )
            pr = client.post("/v1/pair", json={"code": code, "client_id": socket.gethostname()})
            if pr.status_code != 200:
                raise RuntimeError(pr.json().get("detail", pr.text))
            data = pr.json()
            self._base_url = url
            self._token = data["token"]
            self._http = client
            devs = client.get("/v1/devices", headers=self._headers()).json()
            data["devices"] = devs
            data["host"] = host
            data["port"] = port
            self.paired.emit(data)
        except Exception as exc:  # noqa: BLE001
            self.error.emit("Pairing", str(exc))

    @Slot(str)
    def do_scan_dataset(self, folder: str) -> None:
        try:
            m = build_manifest(
                Path(folder),
                workers=4,
                progress_cb=lambda i, n: self.manifest_progress.emit(i, n),
            )
            self.manifest_ready.emit(m)
        except Exception as exc:  # noqa: BLE001
            self.error.emit("Dataset Scan", str(exc))

    @Slot(str, object)
    def do_upload_dataset(self, folder: str, manifest: Manifest) -> None:
        try:
            assert self._http is not None
            self._last_bytes = 0
            self._last_t = time.monotonic()

            def _prog(done: int, total: int) -> None:
                now = time.monotonic()
                dt = max(1e-3, now - self._last_t)
                mbps = ((done - self._last_bytes) / (1024 * 1024)) / dt
                self._last_bytes, self._last_t = done, now
                self.transfer_progress.emit(done, total, mbps)

            res = upload_dataset(self._http, Path(folder), manifest, self._token, progress_cb=_prog)
            self.dataset_ready.emit(res)
        except Exception as exc:  # noqa: BLE001
            self.error.emit("Upload", str(exc))

    @Slot(object)
    def do_submit_job(self, cfg: JobConfig) -> None:
        try:
            assert self._http is not None
            r = self._http.post("/v1/jobs", json=cfg.model_dump(), headers=self._headers())
            if r.status_code != 200:
                raise RuntimeError(r.json().get("detail", r.text))
            job = r.json()
            self.job_submitted.emit(job)
            self.start_monitoring(job["job_id"])
        except Exception as exc:  # noqa: BLE001
            self.error.emit("Submit Job", str(exc))

    def start_monitoring(self, job_id: str) -> None:
        self._monitor_stop.set()
        self._monitor_stop = threading.Event()
        stop_ev = self._monitor_stop

        def _poll() -> None:
            assert self._http is not None
            seen_epochs: set[int] = set()
            while not stop_ev.is_set():
                try:
                    r = self._http.get(f"/v1/jobs/{job_id}", headers=self._headers())
                    if r.status_code == 200:
                        data = r.json()
                        self.telemetry_update.emit({"data": data, "seen_epochs": seen_epochs})
                        for ep in data.get("epochs", []):
                            seen_epochs.add(ep["epoch"])
                        if data["state"] in ("completed", "failed", "cancelled"):
                            break
                except Exception:  # noqa: BLE001
                    pass
                stop_ev.wait(0.35)

        threading.Thread(target=_poll, daemon=True).start()

    @Slot(str, str)
    def do_job_control(self, job_id: str, action: str) -> None:
        try:
            assert self._http is not None
            r = self._http.post(f"/v1/jobs/{job_id}/{action}", headers=self._headers())
            if r.status_code != 200:
                raise RuntimeError(r.json().get("detail", r.text))
            if action == "resume":
                self.start_monitoring(job_id)
        except Exception as exc:  # noqa: BLE001
            self.error.emit("Job Control", str(exc))

    @Slot(str, str)
    def do_download_artifacts(self, job_id: str, out_dir: str) -> None:
        try:
            assert self._http is not None
            dst = Path(out_dir)
            dst.mkdir(parents=True, exist_ok=True)
            arts = self._http.get(f"/v1/jobs/{job_id}/artifacts", headers=self._headers()).json()
            saved: dict[str, str] = {}
            for a in arts:
                kind = a["kind"]
                resp = self._http.get(f"/v1/jobs/{job_id}/artifacts/{kind}", headers=self._headers())
                if resp.status_code == 200:
                    name = Path(a["path"]).name
                    p = dst / name
                    p.write_bytes(resp.content)
                    saved[kind] = str(p)
            self.artifacts_downloaded.emit(str(dst), saved)
        except Exception as exc:  # noqa: BLE001
            self.error.emit("Download Artifacts", str(exc))

    @Slot(str, str, float, float, int)
    def do_query_match(self, job_id: str, image_path: str, tau_high: float, tau_low: float, top_k: int) -> None:
        try:
            assert self._http is not None
            p = Path(image_path)
            with p.open("rb") as f:
                r = self._http.post(
                    "/v1/test",
                    params={"job_id": job_id, "top_k": top_k, "tau_high": tau_high, "tau_low": tau_low},
                    files={"file": (p.name, f, "application/octet-stream")},
                    headers=self._headers(),
                )
            if r.status_code != 200:
                raise RuntimeError(r.json().get("detail", r.text))
            self.query_matched.emit(r.json())
        except Exception as exc:  # noqa: BLE001
            self.error.emit("Query Match", str(exc))

    @Slot(object)
    def do_run_benchmark(self, cfg: JobConfig) -> None:
        try:
            assert self._http is not None
            r = self._http.post("/v1/experiments", json=cfg.model_dump(), headers=self._headers(), timeout=120.0)
            if r.status_code != 200:
                raise RuntimeError(r.json().get("detail", r.text))
            self.benchmark_done.emit(r.json())
        except Exception as exc:  # noqa: BLE001
            self.error.emit("Benchmark", str(exc))
