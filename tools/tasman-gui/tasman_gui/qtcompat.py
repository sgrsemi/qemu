# SPDX-License-Identifier: GPL-2.0-or-later
"""Small compatibility layer for PySide6 (preferred) and PyQt6.

Only Qt 6 bindings are supported: the enum spelling used by the GUI follows
the Qt 6/PySide6 convention.  PySide6 is the reference binding; PyQt6 works
because its QObject signals and enums have the same qualified names apart
from the decorator names mapped below.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

# In the portable Windows payload PySide6 lives under python/Lib/site-packages.
# Point Qt at its plugin directory explicitly; this is harmless for normal
# PyInstaller and development layouts.
_plugin_dir = (
    Path(sys.executable).resolve().parent
    / "Lib"
    / "site-packages"
    / "PySide6"
    / "plugins"
)
if _plugin_dir.is_dir() and not os.environ.get("QT_PLUGIN_PATH"):
    os.environ["QT_PLUGIN_PATH"] = str(_plugin_dir)

try:  # pragma: no cover - import selection is environment dependent
    from PySide6 import QtCore, QtGui, QtWidgets
    from PySide6.QtCore import (
        QSettings,
        QSize,
        Qt,
        QTimer,
        Signal,
        Slot,
    )

    QT_API = "PySide6"
except ImportError:  # pragma: no cover - fallback path
    try:
        from PyQt6 import QtCore, QtGui, QtWidgets
        from PyQt6.QtCore import (
            QSettings,
            QSize,
            Qt,
            QTimer,
        )
        from PyQt6.QtCore import pyqtSignal as Signal
        from PyQt6.QtCore import pyqtSlot as Slot

        QT_API = "PyQt6"
    except ImportError as exc:
        raise ImportError(
            "The Tasman GUI needs PySide6 or PyQt6 (Qt 6).\n"
            "Install it with:\n"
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
