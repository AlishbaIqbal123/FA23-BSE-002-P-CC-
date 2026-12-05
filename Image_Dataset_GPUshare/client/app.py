"""GPUshare Client Desktop Application (PySide6, 7 screens, non-blocking asyncio/QThread).

    python client/app.py
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from matplotlib.backends.backend_qtagg import FigureCanvasQTAgg
from matplotlib.figure import Figure
from PySide6.QtCore import Qt, QThread, Signal
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QComboBox,
    QDoubleSpinBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSpinBox,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from shared import constants as C
from shared.schemas import JobConfig, Manifest
from shared.theme import DARK_QSS, LIGHT_QSS
from client.worker import ClientWorker


class ClientWindow(QMainWindow):
    req_discover = Signal(float)
    req_pair = Signal(str, int, str, str)
    req_scan = Signal(str)
    req_upload = Signal(str, object)
    req_submit = Signal(object)
    req_control = Signal(str, str)
    req_download = Signal(str, str)
    req_match = Signal(str, str, float, float, int)
    req_bench = Signal(object)

    def __init__(self) -> None:
        super().__init__()
        self._dark = True
        self._paired = False
        self._discovered: list[dict] = []
        self._dataset_folder = ""
        self._manifest: Manifest | None = None
        self._dataset_id = ""
        self._job_id = ""
        self._last_cfg: JobConfig | None = None

        self.setWindowTitle("GPUshare Client — Dataset Owner")
        self.resize(1060, 740)
        self._build_ui()
        self._wire_worker()

    def _wire_worker(self) -> None:
        self._thread = QThread(self)
        self._worker = ClientWorker()
        self._worker.moveToThread(self._thread)

        self.req_discover.connect(self._worker.do_discover)
        self.req_pair.connect(self._worker.do_pair)
        self.req_scan.connect(self._worker.do_scan_dataset)
        self.req_upload.connect(self._worker.do_upload_dataset)
        self.req_submit.connect(self._worker.do_submit_job)
        self.req_control.connect(self._worker.do_job_control)
        self.req_download.connect(self._worker.do_download_artifacts)
        self.req_match.connect(self._worker.do_query_match)
        self.req_bench.connect(self._worker.do_run_benchmark)

        self._worker.servers_found.connect(self._on_servers)
        self._worker.paired.connect(self._on_paired)
        self._worker.manifest_progress.connect(lambda i, n: self.scan_bar.setValue(int(100 * i / max(1, n))))
        self._worker.manifest_ready.connect(self._on_manifest)
        self._worker.transfer_progress.connect(self._on_transfer_prog)
        self._worker.dataset_ready.connect(self._on_dataset_ready)
        self._worker.job_submitted.connect(self._on_job_submitted)
        self._worker.telemetry_update.connect(self._on_telemetry)
        self._worker.artifacts_downloaded.connect(self._on_artifacts)
        self._worker.query_matched.connect(self._on_matched)
        self._worker.benchmark_done.connect(self._on_benchmark)
        self._worker.error.connect(lambda title, msg: QMessageBox.warning(self, title, msg))

        self._thread.start()
        self.req_discover.emit(2.5)

    def _build_ui(self) -> None:
        central = QWidget()
        root = QVBoxLayout(central)
        root.setContentsMargins(14, 14, 14, 14)

        top = QHBoxLayout()
        self.conn_banner = QLabel("DISCONNECTED — No GPUshare server paired")
        self.conn_banner.setStyleSheet("font-weight: bold; color: #f59e0b; font-size: 11pt;")
        self.theme_btn = QPushButton("Light Theme")
        self.theme_btn.setObjectName("SecondaryBtn")
        self.theme_btn.clicked.connect(self._toggle_theme)
        top.addWidget(self.conn_banner)
        top.addStretch(1)
        top.addWidget(self.theme_btn)
        root.addLayout(top)

        self.tabs = QTabWidget()
        root.addWidget(self.tabs)

        # 1. Connect
        t1 = QWidget()
        l1 = QVBoxLayout(t1)
        row1 = QHBoxLayout()
        scan_btn = QPushButton("Discover Servers on LAN")
        scan_btn.clicked.connect(lambda: self.req_discover.emit(2.5))
        row1.addWidget(scan_btn)
        row1.addStretch(1)
        l1.addLayout(row1)
        self.srv_list = QListWidget()
        self.srv_list.currentRowChanged.connect(self._fill_from_selected)
        l1.addWidget(self.srv_list)

        form1 = QFormLayout()
        self.ip_edit = QLineEdit(C.CABLE_SERVER_IP)
        self.port_spin = QSpinBox()
        self.port_spin.setRange(1024, 65535)
        self.port_spin.setValue(C.API_PORT)
        self.code_edit = QLineEdit()
        self.code_edit.setPlaceholderText("6-digit code shown on Server")
        self.spki_edit = QLineEdit()
        self.spki_edit.setPlaceholderText("Optional SPKI pin (auto-filled on discovery)")
        form1.addRow("Server IP:", self.ip_edit)
        form1.addRow("API Port:", self.port_spin)
        form1.addRow("Pairing Code:", self.code_edit)
        form1.addRow("SPKI Pin:", self.spki_edit)
        l1.addLayout(form1)
        self.pair_btn = QPushButton("Connect & Pair")
        self.pair_btn.clicked.connect(self._do_pair)
        l1.addWidget(self.pair_btn)
        self.tabs.addTab(t1, "1. Connect")

        # 2. Dataset
        t2 = QWidget()
        l2 = QVBoxLayout(t2)
        b_row = QHBoxLayout()
        pick_btn = QPushButton("Select images/ Folder")
        pick_btn.clicked.connect(self._pick_folder)
        self.ds_lbl = QLabel("No folder selected.")
        b_row.addWidget(pick_btn)
        b_row.addWidget(self.ds_lbl, 1)
        l2.addLayout(b_row)
        self.scan_bar = QProgressBar()
        l2.addWidget(self.scan_bar)
        self.class_table = QTableWidget(0, 2)
        self.class_table.setHorizontalHeaderLabels(["Class / Folder", "Image Count"])
        self.class_table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        l2.addWidget(self.class_table)
        self.upload_btn = QPushButton("Upload Dataset over Wired LAN")
        self.upload_btn.setEnabled(False)
        self.upload_btn.clicked.connect(self._do_upload)
        l2.addWidget(self.upload_btn)
        self.tabs.addTab(t2, "2. Dataset")

        # 3. Configuration
        t3 = QWidget()
        l3 = QFormLayout(t3)
        self.job_name_edit = QLineEdit("cnn-experiment-1")
        self.model_combo = QComboBox()
        for m in ("resnet18", "mobilenet_v3_s", "efficientnet_b0", "resnet50", "vit_tiny"):
            self.model_combo.addItem(m)
        self.epochs_spin = QSpinBox()
        self.epochs_spin.setRange(1, 200)
        self.epochs_spin.setValue(5)
        self.batch_combo = QComboBox()
        self.batch_combo.addItems(["auto", "8", "16", "32", "64", "128", "256"])
        self.lr_spin = QDoubleSpinBox()
        self.lr_spin.setDecimals(5)
        self.lr_spin.setRange(0.00001, 1.0)
        self.lr_spin.setValue(0.0003)
        self.img_spin = QSpinBox()
        self.img_spin.setRange(32, 512)
        self.img_spin.setValue(224)
        self.amp_chk = QCheckBox("Enable Mixed Precision (AMP FP16)")
        self.amp_chk.setChecked(True)
        self.submit_btn = QPushButton("Start Remote Training")
        self.submit_btn.setEnabled(False)
        self.submit_btn.clicked.connect(self._do_submit)
        l3.addRow("Job Name:", self.job_name_edit)
        l3.addRow("CNN Model:", self.model_combo)
        l3.addRow("Epochs:", self.epochs_spin)
        l3.addRow("Batch Size:", self.batch_combo)
        l3.addRow("Learning Rate:", self.lr_spin)
        l3.addRow("Image Size (px):", self.img_spin)
        l3.addRow("", self.amp_chk)
        l3.addRow("", self.submit_btn)
        self.tabs.addTab(t3, "3. Configure")

        # 4. Transfer
        t4 = QWidget()
        l4 = QVBoxLayout(t4)
        self.tx_lbl = QLabel("Waiting for upload...")
        self.tx_bar = QProgressBar()
        l4.addWidget(self.tx_lbl)
        l4.addWidget(self.tx_bar)
        l4.addStretch(1)
        self.tabs.addTab(t4, "4. Transfer")

        # 5. Monitor (Live Curves)
        t5 = QWidget()
        l5 = QVBoxLayout(t5)
        self.mon_status = QLabel("No active job.")
        l5.addWidget(self.mon_status)
        self.fig = Figure(figsize=(7, 3.2), facecolor="#0f172a")
        self.canvas = FigureCanvasQTAgg(self.fig)
        self.ax_loss = self.fig.add_subplot(121)
        self.ax_acc = self.fig.add_subplot(122)
        l5.addWidget(self.canvas)

        m_btns = QHBoxLayout()
        for text, act in [("Pause", "pause"), ("Resume", "resume"), ("Cancel", "cancel")]:
            b = QPushButton(text)
            b.clicked.connect(lambda _=False, a=act: self.req_control.emit(self._job_id, a) if self._job_id else None)
            m_btns.addWidget(b)
        m_btns.addStretch(1)
        l5.addLayout(m_btns)
        self.mon_log = QPlainTextEdit()
        self.mon_log.setReadOnly(True)
        self.mon_log.setMaximumHeight(130)
        l5.addWidget(self.mon_log)
        self.tabs.addTab(t5, "5. Monitor")

        # 6. Results
        t6 = QWidget()
        l6 = QVBoxLayout(t6)
        self.res_summary = QLabel("Complete a job to view model results and download artifacts.")
        self.res_img_lbl = QLabel()
        self.res_img_lbl.setAlignment(Qt.AlignmentFlag.AlignCenter)
        dl_btn = QPushButton("Download Model & Report Package")
        dl_btn.clicked.connect(self._do_download)
        l6.addWidget(self.res_summary)
        l6.addWidget(self.res_img_lbl, 1)
        l6.addWidget(dl_btn)
        self.tabs.addTab(t6, "6. Results")

        # 7. Test & Compare (Query Image Matching + CPU/GPU Benchmark)
        t7 = QWidget()
        l7 = QVBoxLayout(t7)
        q_row = QHBoxLayout()
        pick_q = QPushButton("Pick Query Image & Find Matches")
        pick_q.clicked.connect(self._do_query_match)
        self.tau_spin = QDoubleSpinBox()
        self.tau_spin.setRange(0.1, 0.99)
        self.tau_spin.setValue(0.80)
        self.tau_spin.setPrefix("Threshold: ")
        bench_btn = QPushButton("Run CPU vs GPU Comparison")
        bench_btn.clicked.connect(self._do_bench)
        q_row.addWidget(pick_q)
        q_row.addWidget(self.tau_spin)
        q_row.addStretch(1)
        q_row.addWidget(bench_btn)
        l7.addLayout(q_row)

        self.match_summary = QLabel("Submit a query image after training to see HOW MANY and WHICH dataset images match.")
        self.match_summary.setStyleSheet("font-weight: bold; color: #38bdf8;")
        l7.addWidget(self.match_summary)

        self.match_list = QListWidget()
        self.match_list.setViewMode(QListWidget.ViewMode.IconMode)
        self.match_list.setIconSize(self.match_list.iconSize() * 3)
        self.match_list.setResizeMode(QListWidget.ResizeMode.Adjust)
        l7.addWidget(self.match_list, 1)
        self.bench_lbl = QLabel("")
        l7.addWidget(self.bench_lbl)
        self.tabs.addTab(t7, "7. Test & Match")

        self.setCentralWidget(central)

    # -- Slots -------------------------------------------------------------
    def _toggle_theme(self) -> None:
        self._dark = not self._dark
        QApplication.instance().setStyleSheet(DARK_QSS if self._dark else LIGHT_QSS)
        self.theme_btn.setText("Light Theme" if self._dark else "Dark Theme")

    def _on_servers(self, items: list[dict]) -> None:
        self._discovered = items
        self.srv_list.clear()
        for s in items:
            gpu = f"{s['gpu_name']} ({s['vram_mb']} MB)" if s.get("cuda") else "CPU only"
            self.srv_list.addItem(f"{s['hostname']} — {s['ip']}:{s['api_port']} — {gpu}")
        if items:
            self.srv_list.setCurrentRow(0)

    def _fill_from_selected(self, row: int) -> None:
        if 0 <= row < len(self._discovered):
            s = self._discovered[row]
            self.ip_edit.setText(s["ip"])
            self.port_spin.setValue(int(s["api_port"]))
            self.spki_edit.setText(s.get("spki_sha256", ""))

    def _do_pair(self) -> None:
        self.req_pair.emit(self.ip_edit.text().strip(), self.port_spin.value(),
                           self.code_edit.text().strip(), self.spki_edit.text().strip())

    def _on_paired(self, data: dict) -> None:
        self._paired = True
        self.conn_banner.setText(f"PAIRED — {data['host']}:{data['port']} ({data['gpu_name']})")
        self.conn_banner.setStyleSheet("font-weight: bold; color: #10b981; font-size: 11pt;")
        self.upload_btn.setEnabled(self._manifest is not None)
        # Filter/annotate model choices by server VRAM
        models = (data.get("devices") or {}).get("models") or []
        if models:
            self.model_combo.clear()
            for m in models:
                if m.get("supported", True):
                    self.model_combo.addItem(m["key"])
        self.tabs.setCurrentIndex(1)

    def _pick_folder(self) -> None:
        folder = QFileDialog.getExistingDirectory(self, "Select images/ Dataset Folder")
        if folder:
            self._dataset_folder = folder
            self.ds_lbl.setText(folder)
            self.req_scan.emit(folder)

    def _on_manifest(self, m: Manifest) -> None:
        self._manifest = m
        self.scan_bar.setValue(100)
        counts: dict[str, int] = {}
        for e in m.entries:
            k = e.label or "_unlabeled"
            counts[k] = counts.get(k, 0) + 1
        self.class_table.setRowCount(len(counts))
        for r, (k, v) in enumerate(sorted(counts.items())):
            self.class_table.setItem(r, 0, QTableWidgetItem(k))
            self.class_table.setItem(r, 1, QTableWidgetItem(str(v)))
        self.ds_lbl.setText(f"{self._dataset_folder}  ({len(m.entries)} images, {m.total_bytes/(1024*1024):.1f} MB, {m.mode})")
        self.upload_btn.setEnabled(self._paired and len(m.entries) > 0)
        if not self._paired:
            self.upload_btn.setToolTip("Pair with the Server on Tab 1 first.")

    def _do_upload(self) -> None:
        if self._manifest and self._dataset_folder:
            self.tabs.setCurrentIndex(3)
            self.req_upload.emit(self._dataset_folder, self._manifest)

    def _on_transfer_prog(self, done: int, total: int, mbps: float) -> None:
        self.tx_bar.setValue(int(100 * done / max(1, total)))
        self.tx_lbl.setText(f"Uploaded {done/(1024*1024):.1f} / {total/(1024*1024):.1f} MB  ({mbps:.1f} MB/s)")

    def _on_dataset_ready(self, res: dict) -> None:
        self._dataset_id = res["dataset_id"]
        self.tx_bar.setValue(100)
        self.tx_lbl.setText(f"Dataset READY ({res['valid_count']} valid, {res['reject_count']} rejected)")
        self.submit_btn.setEnabled(True)
        self.tabs.setCurrentIndex(2)

    def _do_submit(self) -> None:
        if not self._dataset_id:
            return
        bs_raw = self.batch_combo.currentText()
        cfg = JobConfig(
            dataset_id=self._dataset_id,
            job_name=self.job_name_edit.text().strip() or "cnn-job",
            model=self.model_combo.currentText(),
            epochs=self.epochs_spin.value(),
            batch_size="auto" if bs_raw == "auto" else int(bs_raw),
            lr=self.lr_spin.value(),
            img_size=self.img_spin.value(),
            amp=self.amp_chk.isChecked(),
        )
        self._last_cfg = cfg
        self.req_submit.emit(cfg)

    def _on_job_submitted(self, job: dict) -> None:
        self._job_id = job["job_id"]
        self.mon_status.setText(f"Job {self._job_id} — state: {job['state']} (batch={job['resolved_batch_size']})")
        self.tabs.setCurrentIndex(4)

    def _on_telemetry(self, payload: dict) -> None:
        data = payload["data"]
        seen = payload["seen_epochs"]
        epochs = data.get("epochs", [])
        self.mon_status.setText(f"Job {data['job_id']} | State: {data['state'].upper()} | Epochs: {len(epochs)}/{data['config']['epochs']}")
        for ep in epochs:
            if ep["epoch"] not in seen:
                self.mon_log.appendPlainText(
                    f"Epoch {ep['epoch']}: train_loss={ep['train_loss']:.4f} val_loss={ep['val_loss']:.4f} val_acc={ep['val_acc']:.4f} ({ep['throughput']:.1f} img/s)"
                )
        if epochs:
            xs = [e["epoch"] for e in epochs]
            self.ax_loss.clear()
            self.ax_loss.plot(xs, [e["train_loss"] for e in epochs], label="Train")
            self.ax_loss.plot(xs, [e["val_loss"] for e in epochs], label="Val")
            self.ax_loss.set_title("Loss")
            self.ax_loss.legend()
            self.ax_acc.clear()
            self.ax_acc.plot(xs, [e["val_acc"] for e in epochs], color="#10b981")
            self.ax_acc.set_title("Val Accuracy")
            self.canvas.draw_idle()
        if data["state"] == "completed":
            self._do_download()

    def _do_download(self) -> None:
        if self._job_id:
            out = str(ROOT / "results" / self._job_id)
            self.req_download.emit(self._job_id, out)

    def _on_artifacts(self, out_dir: str, saved: dict) -> None:
        m_path = saved.get("metrics")
        if m_path and Path(m_path).exists():
            m = json.loads(Path(m_path).read_text(encoding="utf-8"))
            self.res_summary.setText(
                f"Saved to {out_dir}  |  Accuracy: {m.get('accuracy')}  |  Top-5: {m.get('top5_accuracy')}  |  Macro-F1: {m.get('macro_f1')}"
            )
        if saved.get("curves") and Path(saved["curves"]).exists():
            self.res_img_lbl.setPixmap(QPixmap(saved["curves"]).scaled(820, 360, Qt.AspectRatioMode.KeepAspectRatio))
        self.tabs.setCurrentIndex(5)

    def _do_query_match(self) -> None:
        if not self._job_id:
            QMessageBox.information(self, "Query Match", "Run a training job first.")
            return
        img_path, _ = QFileDialog.getOpenFileName(self, "Select Query Image", "", "Images (*.png *.jpg *.jpeg *.bmp *.webp)")
        if img_path:
            self.req_match.emit(self._job_id, img_path, self.tau_spin.value(), max(0.4, self.tau_spin.value() - 0.15), 24)

    def _on_matched(self, res: dict) -> None:
        c = res["counts"]
        pred = res["prediction"]
        self.match_summary.setText(
            f"Prediction: {pred['label']} ({pred['confidence']*100:.1f}%)  |  "
            f"Matched: {c['total_matched']} / {res['dataset_size']}  "
            f"(exact={c['exact']}, near_dup={c['near_duplicate']}, strong={c['same_class_strong']}, weak={c['same_class_weak']})  "
            f"[{res['query_ms']} ms]"
        )
        self.match_list.clear()
        for m in res["matches"]:
            item = QListWidgetItem(f"{m['rel_path']}\n[{m['tier']}] {m['score']*100:.1f}%")
            if self._dataset_folder:
                local_img = Path(self._dataset_folder) / m["rel_path"]
                if local_img.exists():
                    item.setIcon(QPixmap(str(local_img)))
            self.match_list.addItem(item)

    def _do_bench(self) -> None:
        if self._last_cfg:
            self.req_bench.emit(self._last_cfg)

    def _on_benchmark(self, res: dict) -> None:
        lines = [f"{r['device'].upper()} ({r['device_name']}): {r['throughput_img_s']} img/s in {r['wall_clock_s']}s"
                 for r in res.get("results", [])]
        self.bench_lbl.setText("  |  ".join(lines) + f"  |  Speedup: {res.get('speedup', 1.0)}x")

    def closeEvent(self, event) -> None:
        self._thread.quit()
        self._thread.wait(2000)
        super().closeEvent(event)


def main() -> int:
    app = QApplication(sys.argv[:1])
    app.setStyleSheet(DARK_QSS)
    win = ClientWindow()
    win.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
