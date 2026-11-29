"""Wires FastAPI, JobManager, Trainer Worker, Retrieval Index, Benchmark Runner, and WebSocket push."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any

from fastapi import FastAPI

from shared.schemas import JobConfig
from .api import create_app
from .benchmark import run_benchmark_probe
from .retrieval.index import query_dataset, save_index
from .trainer.worker import run_job

LOG = logging.getLogger("gpushare.runtime")


def build_server_app(
    data_dir: Path,
    pairing_code: str,
    server_id: str = "gpushare-srv",
    spki_sha256: str = "",
    start_dispatcher: bool = True,
) -> FastAPI:
    """Create the complete GPUshare FastAPI server with all subsystems wired."""
    loop_ref: dict[str, asyncio.AbstractEventLoop | None] = {"loop": None}

    def _emit_ws(job_id: str, payload: dict[str, Any]) -> None:
        loop = loop_ref.get("loop")
        hub = app.state.ws_hub.get(job_id, set())
        if not loop or not hub:
            return
        for ws in list(hub):
            try:
                asyncio.run_coroutine_threadsafe(ws.send_json(payload), loop)
            except Exception:  # noqa: BLE001
                pass

    def _runner(job_id: str) -> None:
        run_job(
            db=app.state.db,
            store=app.state.store,
            job_mgr=app.state.job_mgr,
            job_id=job_id,
            emit_cb=_emit_ws,
            post_index_cb=lambda ds_id, jid, feats, rows: save_index(app.state.store, ds_id, jid, feats, rows),
        )

    def _test_handler(job_id: str, filename: str, raw: bytes, top_k: int, tau_high: float, tau_low: float):
        return query_dataset(
            app.state.db, app.state.store, job_id, filename, raw,
            top_k=top_k, tau_high=tau_high, tau_low=tau_low,
        )

    def _exp_handler(cfg: JobConfig):
        return run_benchmark_probe(app.state.db, app.state.store, cfg)

    app = create_app(
        data_dir=data_dir,
        pairing_code=pairing_code,
        server_id=server_id,
        spki_sha256=spki_sha256,
        job_runner=_runner,
        test_handler=_test_handler,
        experiment_handler=_exp_handler,
        start_dispatcher=start_dispatcher,
    )

    @app.on_event("startup")
    async def _capture_loop():
        loop_ref["loop"] = asyncio.get_running_loop()

    return app
