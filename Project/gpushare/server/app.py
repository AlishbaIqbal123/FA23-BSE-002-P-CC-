"""GPUshare Server Desktop Application (PySide6, 4 screens + background tray mode).

    python server/app.py [--port 8443] [--no-auto-start]
"""

from __future__ import annotations

import argparse
import json
import os
import socket
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import uvicorn
from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QAction
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSpinBox,
    QSystemTrayIcon,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from shared import constants as C
from shared.discovery import DiscoveryResponder
from shared.netinfo import primary_lan_ip
from shared.schemas import ServerAnnouncement
from shared.security import ensure_self_signed_cert, new_pairing_code, spki_sha256
from shared.theme import DARK_QSS, LIGHT_QSS
from server.job_manager import probe_gpu
from server.runtime import build_server_app
from server.trainer.telemetry import sample_gpu_stats


def _make_card(title: str) -> tuple[QFrame, QVBoxLayout]:
    card = QFrame()
    card.setObjectName("Card")
    lay = QVBoxLayout(card)
    lay.setContentsMargins(14, 12, 14, 12)
    lay.setSpacing(8)
    hdr = QLabel(title.upper())
    hdr.setStyleSheet("font-size: 9pt; font-weight: bold; color: #93c5fd; letter-spacing: 0.5px;")
    lay.addWidget(hdr)
    return card, lay


class ServerWindow(QMainWindow):
    _log_signal = Signal(str)
    _server_stopped_signal = Signal(str)

    def __init__(self, data_dir: Path, port: int = C.API_PORT, auto_start: bool = True) -> None:
        super().__init__()
        self.data_dir = data_dir
        self.default_port = port
        self._dark = True

        self.host = socket.gethostname()
        self.ip = primary_lan_ip()
        self.cert_path, self.key_path = ensure_self_signed_cert(
            self.data_dir / "tls", self.host, [self.ip, "127.0.0.1"]
        )
        self.fp = spki_sha256(self.cert_path)
        self.pairing_code = new_pairing_code()

        self._api_app = None
        self._uvicorn_server: uvicorn.Server | None = None
        self._api_thread: threading.Thread | None = None
        self._responder: DiscoveryResponder | None = None

        self.setWindowTitle(f"GPUshare Server — {self.host}")
        self.resize(1000, 700)
        self._build_ui()
        self._setup_tray()

        self._log_signal.connect(self._append_log)
        self._server_stopped_signal.connect(self._on_server_crashed)

        self._timer = QTimer(self)
        self._timer.timeout.connect(self._refresh_stats)
        self._timer.start(500)  # 2 Hz UI refresh

        if auto_start:
            QTimer.singleShot(150, self.start_server)

    def _build_ui(self) -> None:
        central = QWidget()
        root = QVBoxLayout(central)
        root.setContentsMargins(14, 14, 14, 14)
        root.setSpacing(10)

        # Header bar
        top = QHBoxLayout()
        title = QLabel(f"GPUshare Server  |  {self.host}  ({self.ip})")
        title.setStyleSheet("font-size: 14pt; font-weight: bold;")
        self.status_badge = QLabel("● STOPPED")
        self.status_badge.setStyleSheet("font-weight: bold; color: #f59e0b; padding: 0 10px;")
        self.theme_btn = QPushButton("Light Theme")
        self.theme_btn.setObjectName("SecondaryBtn")
        self.theme_btn.clicked.connect(self._toggle_theme)
        self.tray_btn = QPushButton("Run in Background")
        self.tray_btn.setObjectName("SecondaryBtn")
        self.tray_btn.clicked.connect(self.hide)
        top.addWidget(title)
        top.addWidget(self.status_badge)
        top.addStretch(1)
        top.addWidget(self.theme_btn)
        top.addWidget(self.tray_btn)
        root.addLayout(top)

        self.tabs = QTabWidget()
        root.addWidget(self.tabs)

        # 1. Dashboard (3 balanced cards — no blank void)
        dash = QWidget()
        dl = QVBoxLayout(dash)
        dl.setContentsMargins(12, 12, 12, 12)
        dl.setSpacing(12)

        # Card 1: Connection & Pairing
        c_net, c_net_l = _make_card("Server & Wired LAN Pairing")
        ctrl = QHBoxLayout()
        ctrl.addWidget(QLabel("HTTPS / WSS Port:"))
        self.port_spin = QSpinBox()
        self.port_spin.setRange(1024, 65535)
        self.port_spin.setValue(self.default_port)
        self.start_btn = QPushButton("Start GPUshare Server")
        self.start_btn.clicked.connect(self._toggle_server)
        copy_code_btn = QPushButton("Copy Pairing Code")
        copy_code_btn.setObjectName("SecondaryBtn")
        copy_code_btn.clicked.connect(lambda: QApplication.clipboard().setText(self.pairing_code))
        ctrl.addWidget(self.port_spin)
        ctrl.addWidget(self.start_btn)
        ctrl.addWidget(copy_code_btn)
        ctrl.addStretch(1)
        c_net_l.addLayout(ctrl)

        self.pair_lbl = QLabel(
            f"Pairing Code:  {self.pairing_code}     |     LAN IP:  {self.ip}     |     "
            f"Discovery:  UDP {C.DISCOVERY_PORT}     |     SPKI:  {self.fp[:20]}..."
        )
        self.pair_lbl.setStyleSheet("font-size: 11.5pt; font-weight: bold; color: #38bdf8; padding: 4px 0;")
        c_net_l.addWidget(self.pair_lbl)
        dl.addWidget(c_net)

        # Card 2: Hardware & GPU Telemetry
        c_gpu, c_gpu_l = _make_card("Hardware & GPU Telemetry")
        caps = probe_gpu()
        self.gpu_lbl = QLabel(
            f"Compute Device: {caps['gpu_name']}   |   VRAM: {caps['vram_total_mb']} MB   |   "
            f"CUDA: {caps['cuda']}   |   CPU Cores: {os.cpu_count() or 1}"
        )
        self.gpu_lbl.setStyleSheet("font-weight: 600;")
        c_gpu_l.addWidget(self.gpu_lbl)

        bars = QGridLayout()
        self.util_bar = QProgressBar()
        self.util_bar.setFormat("GPU Utilization: %p%")
        self.vram_bar = QProgressBar()
        self.vram_bar.setFormat("VRAM Used: %v / %m MB")
        bars.addWidget(self.util_bar, 0, 0)
        bars.addWidget(self.vram_bar, 0, 1)
        c_gpu_l.addLayout(bars)

        self.temp_lbl = QLabel("Temp: -- °C  |  Power: -- W  |  Active Jobs: 0  |  Queued: 0")
        c_gpu_l.addWidget(self.temp_lbl)
        dl.addWidget(c_gpu)

        # Card 3: Live Server Event Log (fills remaining space cleanly)
        c_log, c_log_l = _make_card("Live Server Activity Log")
        self.dash_log = QPlainTextEdit()
        self.dash_log.setReadOnly(True)
        self.dash_log.setPlaceholderText("Server startup, discovery, pairing, and job events appear here...")
        c_log_l.addWidget(self.dash_log)
        dl.addWidget(c_log, 1)

        self.tabs.addTab(dash, "1. Dashboard")

        # 2. Queue
        q_tab = QWidget()
        ql = QVBoxLayout(q_tab)
        self.queue_table = QTableWidget(0, 6)
        self.queue_table.setHorizontalHeaderLabels(["Job ID", "Name", "Model", "State", "Client", "Batch"])
        self.queue_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        ql.addWidget(self.queue_table)
        q_btns = QHBoxLayout()
        for label, act in [("Pause Selected", "pause"), ("Resume Selected", "resume"), ("Cancel Selected", "cancel")]:
            b = QPushButton(label)
            b.clicked.connect(lambda _=False, a=act: self._job_action(a))
            q_btns.addWidget(b)
        q_btns.addStretch(1)
        ql.addLayout(q_btns)
        self.tabs.addTab(q_tab, "2. Queue")

        # 3. Monitor
        m_tab = QWidget()
        ml = QVBoxLayout(m_tab)
        self.mon_lbl = QLabel("No active job.")
        self.mon_log = QPlainTextEdit()
        self.mon_log.setReadOnly(True)
        ml.addWidget(self.mon_lbl)
        ml.addWidget(self.mon_log)
        self.tabs.addTab(m_tab, "3. Monitor")

        # 4. Artifacts
        a_tab = QWidget()
        al = QVBoxLayout(a_tab)
        self.art_table = QTableWidget(0, 4)
        self.art_table.setHorizontalHeaderLabels(["Job ID", "Name", "State", "Folder"])
        self.art_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        open_btn = QPushButton("Open Server Data Folder")
        open_btn.clicked.connect(lambda: os.startfile(str(self.data_dir)) if os.name == "nt" else None)
        al.addWidget(self.art_table)
        al.addWidget(open_btn)
        self.tabs.addTab(a_tab, "4. Artifacts")

        self.setCentralWidget(central)

    def _setup_tray(self) -> None:
        self._tray = QSystemTrayIcon(self)
        menu = QMenu()
        show_act = QAction("Show Server Dashboard", self)
        show_act.triggered.connect(self.showNormal)
        quit_act = QAction("Quit", self)
        quit_act.triggered.connect(QApplication.quit)
        menu.addAction(show_act)
        menu.addAction(quit_act)
        self._tray.setContextMenu(menu)
        self._tray.setToolTip("GPUshare Server (Background)")
        self._tray.show()

    def _append_log(self, line: str) -> None:
        ts = time.strftime("%H:%M:%S")
        self.dash_log.appendPlainText(f"[{ts}] {line}")

    def _on_server_crashed(self, err: str) -> None:
        self.stop_server()
        self._append_log(f"ERROR: Server failed to start: {err}")
        QMessageBox.critical(self, "Server Startup Error", err)

    def _toggle_theme(self) -> None:
        self._dark = not self._dark
        QApplication.instance().setStyleSheet(DARK_QSS if self._dark else LIGHT_QSS)
        self.theme_btn.setText("Light Theme" if self._dark else "Dark Theme")

    def _toggle_server(self) -> None:
        if self._uvicorn_server is None:
            self.start_server()
        else:
            self.stop_server()

    def start_server(self) -> None:
        if self._uvicorn_server is not None:
            return
        port = self.port_spin.value()
        self.ip = primary_lan_ip()
        self._api_app = build_server_app(
            data_dir=self.data_dir,
            pairing_code=self.pairing_code,
            server_id=self.fp[:16],
            spki_sha256=self.fp,
            start_dispatcher=True,
        )
        cfg = uvicorn.Config(
            self._api_app,
            host="0.0.0.0",
            port=port,
            ssl_certfile=str(self.cert_path),
            ssl_keyfile=str(self.key_path),
            log_level="warning",
        )
        srv = uvicorn.Server(cfg)
        self._uvicorn_server = srv

        def _run_uvicorn() -> None:
            try:
                srv.run()
            except BaseException as exc:  # noqa: BLE001
                self._server_stopped_signal.emit(str(exc))

        self._api_thread = threading.Thread(target=_run_uvicorn, daemon=True)
        self._api_thread.start()

        caps = probe_gpu()
        self._responder = DiscoveryResponder(
            lambda peer: (
                self._log_signal.emit(f"Discovery ping answered for {peer}"),
                ServerAnnouncement(
                    server_id=self.fp[:16], hostname=self.host, ip=primary_lan_ip(),
                    api_port=port, spki_sha256=self.fp, gpu_name=caps["gpu_name"],
                    vram_mb=caps["vram_total_mb"], cuda=caps["cuda"],
                ),
            )[1]
        )
        self._responder.start()
        self.start_btn.setText("Stop Server")
        self.start_btn.setObjectName("DangerBtn")
        self.start_btn.setStyle(self.start_btn.style())
        self.status_badge.setText(f"● LISTENING :{port}")
        self.status_badge.setStyleSheet("font-weight: bold; color: #10b981; padding: 0 10px;")
        self.port_spin.setEnabled(False)
        self._append_log(
            f"Server listening on https://0.0.0.0:{port} (LAN IP: {self.ip}) | "
            f"Discovery on udp/{C.DISCOVERY_PORT} | Pairing Code: {self.pairing_code}"
        )

    def stop_server(self) -> None:
        if self._responder:
            self._responder.stop()
            self._responder = None
        if self._uvicorn_server:
            self._uvicorn_server.should_exit = True
            self._uvicorn_server = None
        self.start_btn.setText("Start GPUshare Server")
        self.start_btn.setObjectName("")
        self.start_btn.setStyle(self.start_btn.style())
        self.status_badge.setText("● STOPPED")
        self.status_badge.setStyleSheet("font-weight: bold; color: #f59e0b; padding: 0 10px;")
        self.port_spin.setEnabled(True)
        self._append_log("Server stopped.")

    def _job_action(self, action: str) -> None:
        if not self._api_app:
            return
        row = self.queue_table.currentRow()
        if row < 0:
            return
        jid = self.queue_table.item(row, 0).text()
        try:
            getattr(self._api_app.state.job_mgr, action)(jid)
            self._append_log(f"Operator triggered {action} on {jid}")
        except Exception as exc:  # noqa: BLE001
            QMessageBox.warning(self, "Job Control", str(exc))

    def _refresh_stats(self) -> None:
        st = sample_gpu_stats()
        self.util_bar.setValue(st["gpu_util_pct"])
        total_v = max(1, st["vram_total_mb"])
        self.vram_bar.setMaximum(total_v)
        self.vram_bar.setValue(st["vram_used_mb"])
        jobs = self._api_app.state.db.list_jobs() if self._api_app else []
        active_n = sum(1 for j in jobs if j["state"] == "training")
        queued_n = sum(1 for j in jobs if j["state"] == "queued")
        self.temp_lbl.setText(
            f"Temp: {st['temp_c']} °C   |   Power: {st['power_w']} W   |   "
            f"Active Jobs: {active_n}   |   Queued: {queued_n}"
        )
        if not self._api_app:
            return

        self.queue_table.setRowCount(len(jobs))
        completed = []
        active_job = None
        for r, j in enumerate(jobs):
            cfg = json.loads(j["config_json"])
            vals = [j["job_id"], j["job_name"], cfg.get("model", ""), j["state"],
                    j["submitted_by"], str(j["resolved_batch_size"])]
            for c, val in enumerate(vals):
                self.queue_table.setItem(r, c, QTableWidgetItem(val))
            if j["state"] == "training":
                active_job = j
            if j["state"] == "completed":
                completed.append(j)

        self.art_table.setRowCount(len(completed))
        for r, j in enumerate(completed):
            jdir = str(self._api_app.state.store.job_dir(j["job_id"]))
            for c, val in enumerate([j["job_id"], j["job_name"], j["state"], jdir]):
                self.art_table.setItem(r, c, QTableWidgetItem(val))

        if active_job:
            jdir = self._api_app.state.store.job_dir(active_job["job_id"])
            snap_p = jdir / "telemetry.json"
            if snap_p.exists():
                try:
                    snap = json.loads(snap_p.read_text(encoding="utf-8"))
                    self.mon_lbl.setText(
                        f"Job {active_job['job_id']} | Epoch {snap.get('epoch', 0)}/{snap.get('epochs', 0)} | "
                        f"Loss: {snap.get('loss', 0)} | Val Acc: {snap.get('val_acc', 0)}"
                    )
                except Exception:  # noqa: BLE001
                    pass
            log_p = jdir / "logs" / "train.log"
            if log_p.exists():
                self.mon_log.setPlainText(log_p.read_text(encoding="utf-8")[-4000:])


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=C.API_PORT)
    ap.add_argument("--auto-start", action="store_true", default=True)
    ap.add_argument("--no-auto-start", dest="auto_start", action="store_false")
    ap.add_argument("--data", type=Path, default=(Path(sys.executable).resolve().parent if getattr(sys, "frozen", False) else ROOT / "server") / "data")
    args = ap.parse_args()

    app = QApplication(sys.argv[:1])
    app.setStyleSheet(DARK_QSS)
    win = ServerWindow(data_dir=args.data, port=args.port, auto_start=args.auto_start)
    win.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
