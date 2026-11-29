"""Dark and light Qt stylesheets for GPUshare PySide6 desktop apps."""

from __future__ import annotations

DARK_QSS = """
QMainWindow, QWidget, QDialog {
    background-color: #0f172a;
    color: #e2e8f0;
    font-family: "Segoe UI", "Calibri", sans-serif;
    font-size: 10pt;
}
QTabWidget::pane {
    border: 1px solid #1e293b;
    background: #0f172a;
    border-radius: 6px;
}
QTabBar::tab {
    background: #1e293b;
    color: #94a3b8;
    padding: 8px 16px;
    margin-right: 4px;
    border-top-left-radius: 6px;
    border-top-right-radius: 6px;
}
QTabBar::tab:selected {
    background: #2563eb;
    color: #ffffff;
    font-weight: bold;
}
QFrame#Card {
    background-color: #1e293b;
    border: 1px solid #334155;
    border-radius: 8px;
}
QPushButton {
    background-color: #2563eb;
    color: #ffffff;
    border: none;
    padding: 7px 14px;
    border-radius: 5px;
    font-weight: 600;
}
QPushButton:hover { background-color: #3b82f6; }
QPushButton:disabled { background-color: #334155; color: #64748b; }
QPushButton#DangerBtn { background-color: #dc2626; }
QPushButton#DangerBtn:hover { background-color: #ef4444; }
QPushButton#SecondaryBtn { background-color: #334155; }
QPushButton#SecondaryBtn:hover { background-color: #475569; }
QLineEdit, QSpinBox, QDoubleSpinBox, QComboBox, QTextEdit, QPlainTextEdit {
    background-color: #0f172a;
    color: #f1f5f9;
    border: 1px solid #334155;
    border-radius: 5px;
    padding: 5px 8px;
}
QTableWidget, QListWidget {
    background-color: #0f172a;
    color: #e2e8f0;
    border: 1px solid #334155;
    gridline-color: #1e293b;
    border-radius: 5px;
}
QHeaderView::section {
    background-color: #1e293b;
    color: #93c5fd;
    padding: 6px;
    border: none;
    font-weight: bold;
}
QProgressBar {
    background-color: #1e293b;
    border: 1px solid #334155;
    border-radius: 5px;
    text-align: center;
    color: #ffffff;
    height: 20px;
}
QProgressBar::chunk {
    background-color: #10b981;
    border-radius: 4px;
}
"""

LIGHT_QSS = """
QMainWindow, QWidget, QDialog {
    background-color: #f8fafc;
    color: #0f172a;
    font-family: "Segoe UI", "Calibri", sans-serif;
    font-size: 10pt;
}
QTabBar::tab {
    background: #e2e8f0;
    color: #334155;
    padding: 8px 16px;
    margin-right: 4px;
    border-top-left-radius: 6px;
    border-top-right-radius: 6px;
}
QTabBar::tab:selected {
    background: #1d4ed8;
    color: #ffffff;
    font-weight: bold;
}
QPushButton {
    background-color: #1d4ed8;
    color: #ffffff;
    border: none;
    padding: 7px 14px;
    border-radius: 5px;
    font-weight: 600;
}
QPushButton:disabled { background-color: #cbd5e1; color: #64748b; }
"""
