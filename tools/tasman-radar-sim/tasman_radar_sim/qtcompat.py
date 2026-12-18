# SPDX-License-Identifier: GPL-2.0-or-later
"""Small Qt 6 compatibility layer (PySide6 preferred, PyQt6 fallback)."""

from __future__ import annotations

try:  # pragma: no cover - depends on the host environment
    from PySide6 import QtCore, QtGui, QtWidgets
    from PySide6.QtCore import QSettings, QSize, Qt, QTimer, Signal, Slot

    QT_API = "PySide6"
except ImportError:  # pragma: no cover - fallback path
    try:
        from PyQt6 import QtCore, QtGui, QtWidgets
        from PyQt6.QtCore import QSettings, QSize, Qt, QTimer
        from PyQt6.QtCore import pyqtSignal as Signal
        from PyQt6.QtCore import pyqtSlot as Slot

        QT_API = "PyQt6"
    except ImportError as exc:
        raise ImportError(
            "The Tasman radar simulator GUI needs PySide6 or PyQt6 (Qt 6).\n"
            "Install one with:\n"
            "  python3 -m pip install PySide6\n"
            "or:\n"
            "  python3 -m pip install PyQt6"
        ) from exc

QT_VERSION = QtCore.qVersion()
QApplication = QtWidgets.QApplication

__all__ = [
    "QApplication",
    "QSettings",
    "QSize",
    "QT_API",
    "QT_VERSION",
    "Qt",
    "QtCore",
    "QtGui",
    "QtWidgets",
    "QTimer",
    "Signal",
    "Slot",
]
