# SPDX-License-Identifier: GPL-2.0-or-later
"""Qt main window for the Tasman FMCW radar ambience simulator."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from . import __version__
from .analysis import Acquisition, simulate_acquisition
from .config import (
    AntennaElement,
    ConfigError,
    PointScatterer,
    ReceiverConfig,
    SimulationConfig,
    WaveformConfig,
    default_config,
    load_config,
    save_config,
)
from .qtcompat import (
    QSettings,
    QT_API,
    QT_VERSION,
    Qt,
    QtGui,
    QtWidgets,
    QTimer,
)
from .server import (
    DEFAULT_ADC_ENDPOINT,
    DEFAULT_RFPLL_ENDPOINT,
    RadarStreamServer,
)

WINDOW_TITLE = "Tasman FMCW Radar Ambience Simulator"


# ---------------------------------------------------------------------------
# Plot widgets (pure QPainter, no plotting dependency)
# ---------------------------------------------------------------------------


class PlotWidget(QtWidgets.QWidget):
    """A compact line plot with its own axes."""

    def __init__(self, parent: QtWidgets.QWidget | None = None) -> None:
        super().__init__(parent)
        self._x: list[float] = []
        self._y: list[float] = []
        self._title = ""
        self._xlabel = ""
        self._ylabel = ""
        self.setMinimumHeight(150)

    def set_series(self, x, y, *, title: str = "", xlabel: str = "",
                   ylabel: str = "") -> None:
        self._x = [float(value) for value in x]
        self._y = [float(value) for value in y]
        self._title = title
        self._xlabel = xlabel
        self._ylabel = ylabel
        self.update()

    def clear(self) -> None:
        self._x = []
        self._y = []
        self.update()

    def paintEvent(self, _event) -> None:  # noqa: N802
        painter = QtGui.QPainter(self)
        painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing, True)
        painter.fillRect(self.rect(), QtGui.QColor(255, 255, 255))
        width = self.width()
        height = self.height()
        if len(self._x) < 2 or len(self._y) != len(self._x):
            painter.setPen(QtGui.QColor(90, 90, 90))
            painter.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter,
                             self._title or "No data")
            painter.end()
            return

        left, right, top, bottom = 66, 16, 28, 40
        plot_w = max(1, width - left - right)
        plot_h = max(1, height - top - bottom)
        xmin, xmax = min(self._x), max(self._x)
        ymin, ymax = min(self._y), max(self._y)
        if xmax == xmin:
            xmax = xmin + 1.0
        if ymax == ymin:
            pad = abs(ymin) * 0.05 + 1.0
            ymin -= pad
            ymax += pad
        else:
            pad = (ymax - ymin) * 0.08
            ymin -= pad
            ymax += pad

        def px(value: float) -> float:
            return left + (value - xmin) / (xmax - xmin) * plot_w

        def py(value: float) -> float:
            return top + (ymax - value) / (ymax - ymin) * plot_h

        font = QtGui.QFont(self.font())
        font.setPointSizeF(max(7.0, font.pointSizeF() - 1.0))
        painter.setFont(font)
        grid_pen = QtGui.QPen(QtGui.QColor(225, 225, 225))
        grid_pen.setWidth(1)
        axis_pen = QtGui.QPen(QtGui.QColor(80, 80, 80))
        axis_pen.setWidth(1)
        text_pen = QtGui.QPen(QtGui.QColor(30, 30, 30))

        for index in range(5):
            fraction = index / 4.0
            y_value = ymin + (ymax - ymin) * fraction
            y_pos = int(py(y_value))
            painter.setPen(grid_pen)
            painter.drawLine(left, y_pos, left + plot_w, y_pos)
            painter.setPen(text_pen)
            painter.drawText(
                QtCoreRect(0, y_pos - 8, left - 6, 16),
                Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
                f"{y_value:.4g}",
            )
        for index in range(5):
            fraction = index / 4.0
            x_value = xmin + (xmax - xmin) * fraction
            x_pos = int(px(x_value))
            painter.setPen(grid_pen)
            painter.drawLine(x_pos, top, x_pos, top + plot_h)
            painter.setPen(text_pen)
            painter.drawText(
                QtCoreRect(x_pos - 45, top + plot_h + 4, 90, 18),
                Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop,
                f"{x_value:.4g}",
            )

        painter.setPen(axis_pen)
        painter.drawRect(left, top, plot_w, plot_h)
        path = QtGui.QPainterPath()
        path.moveTo(px(self._x[0]), py(self._y[0]))
        for x_value, y_value in zip(self._x[1:], self._y[1:]):
            path.lineTo(px(x_value), py(y_value))
        trace_pen = QtGui.QPen(QtGui.QColor(0, 110, 200))
        trace_pen.setWidthF(1.5)
        painter.setPen(trace_pen)
        painter.drawPath(path)

        painter.setPen(text_pen)
        title_font = QtGui.QFont(self.font())
        title_font.setBold(True)
        painter.setFont(title_font)
        painter.drawText(
            QtCoreRect(left, 4, plot_w, top - 4),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            self._title,
        )
        painter.setFont(font)
        painter.drawText(
            QtCoreRect(left, top + plot_h + 22, plot_w, 16),
            Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop,
            self._xlabel,
        )
        painter.drawText(
            QtCoreRect(0, 4, left - 6, 18),
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
            self._ylabel,
        )
        painter.end()


def QtCoreRect(x: float, y: float, w: float, h: float):
    """QPointF/QSize independent integer rectangle helper."""

    from .qtcompat import QtCore

    return QtCore.QRect(int(x), int(y), int(w), int(h))


class HeatmapWidget(QtWidgets.QWidget):
    """A compact 2-D magnitude map drawn from a list of rows."""

    def __init__(self, parent: QtWidgets.QWidget | None = None) -> None:
        super().__init__(parent)
        self._data: list[list[float]] = []
        self._title = ""
        self._xlabel = ""
        self._ylabel = ""
        self.setMinimumHeight(240)

    def set_data(self, data, *, title: str = "", xlabel: str = "",
                 ylabel: str = "") -> None:
        self._data = [[float(value) for value in row] for row in data]
        self._title = title
        self._xlabel = xlabel
        self._ylabel = ylabel
        self.update()

    @staticmethod
    def _colour(fraction: float) -> int:
        fraction = max(0.0, min(1.0, fraction))
        stops = (
            (0.0, (0, 0, 128)),
            (0.25, (0, 128, 255)),
            (0.5, (0, 255, 255)),
            (0.75, (255, 255, 0)),
            (1.0, (255, 0, 0)),
        )
        for index in range(len(stops) - 1):
            low_t, low_rgb = stops[index]
            high_t, high_rgb = stops[index + 1]
            if fraction <= high_t:
                span = high_t - low_t
                local = 0.0 if span <= 0 else (fraction - low_t) / span
                red = int(low_rgb[0] + (high_rgb[0] - low_rgb[0]) * local)
                green = int(low_rgb[1] + (high_rgb[1] - low_rgb[1]) * local)
                blue = int(low_rgb[2] + (high_rgb[2] - low_rgb[2]) * local)
                return (255 << 24) | (red << 16) | (green << 8) | blue
        return (255 << 24) | (255 << 16)

    def paintEvent(self, _event) -> None:  # noqa: N802
        painter = QtGui.QPainter(self)
        painter.fillRect(self.rect(), QtGui.QColor(255, 255, 255))
        width, height = self.width(), self.height()
        left, right, top, bottom = 66, 16, 34, 40
        plot_w = max(1, width - left - right)
        plot_h = max(1, height - top - bottom)
        painter.setPen(QtGui.QColor(30, 30, 30))
        painter.drawText(
            QtCoreRect(left, 4, plot_w, top - 4),
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter,
            self._title,
        )
        if not self._data or not self._data[0]:
            painter.setPen(QtGui.QColor(90, 90, 90))
            painter.drawText(
                QtCoreRect(left, top, plot_w, plot_h),
                Qt.AlignmentFlag.AlignCenter,
                "Run a synthetic capture",
            )
            painter.end()
            return
        rows = len(self._data)
        cols = len(self._data[0])
        flat = [value for row in self._data for value in row[:cols]]
        low, high = min(flat), max(flat)
        if high <= low:
            high = low + 1.0
        image = QtGui.QImage(cols, rows, QtGui.QImage.Format.Format_RGB32)
        for row_index, row in enumerate(self._data):
            # The velocity axis is ordered from negative to positive; draw it
            # bottom-to-top so positive velocities are at the top.
            image_row = rows - 1 - row_index
            for col_index in range(cols):
                fraction = (row[col_index] - low) / (high - low)
                image.setPixel(col_index, image_row,
                               self._colour(fraction))
        painter.drawImage(QtCoreRect(left, top, plot_w, plot_h), image)
        painter.setPen(QtGui.QColor(60, 60, 60))
        painter.drawRect(left, top, plot_w, plot_h)
        painter.setPen(QtGui.QColor(30, 30, 30))
        painter.drawText(
            QtCoreRect(left, top + plot_h + 20, plot_w, 16),
            Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop,
            self._xlabel,
        )
        painter.drawText(
            QtCoreRect(0, 4, left - 6, 18),
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter,
            self._ylabel,
        )
        painter.drawText(
            QtCoreRect(left, height - 20, plot_w, 16),
            Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignTop,
            f"colour range {low:.1f} .. {high:.1f} dB",
        )
        painter.end()


# ---------------------------------------------------------------------------
# Main window
# ---------------------------------------------------------------------------


class MainWindow(QtWidgets.QMainWindow):
    """Configuration and live-stream frontend for the ambience simulator."""

    def __init__(
        self,
        *,
        settings: QSettings | None = None,
        initial_config: SimulationConfig | None = None,
        rfpll_endpoint: str | None = None,
        adc_endpoint: str | None = None,
        auto_start: bool = False,
        parent: QtWidgets.QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._settings = settings if settings is not None else QSettings()
        self._server: RadarStreamServer | None = None
        self._closing = False
        self._updating = False
        self.setWindowTitle(WINDOW_TITLE)
        self.resize(1380, 900)

        if rfpll_endpoint is None:
            rfpll_endpoint = self._setting_str(
                "server/rfpll_endpoint", DEFAULT_RFPLL_ENDPOINT
            )
        if adc_endpoint is None:
            adc_endpoint = self._setting_str(
                "server/adc_endpoint", DEFAULT_ADC_ENDPOINT
            )
        self._initial_endpoints = (rfpll_endpoint, adc_endpoint)

        self._build_ui()
        self._build_menus()
        self._connect_signals()
        self._apply_config_to_controls(
            initial_config if initial_config is not None else default_config()
        )
        self.rfpll_endpoint_edit.setText(rfpll_endpoint)
        self.adc_endpoint_edit.setText(adc_endpoint)
        self._update_qemu_preview()

        self._timer = QTimer(self)
        self._timer.setInterval(200)
        self._timer.timeout.connect(self._refresh_live)
        self._timer.start()

        if auto_start:
            QTimer.singleShot(0, self.start_server)

    # -- settings helpers ----------------------------------------------
    def _setting_str(self, key: str, default: str) -> str:
        value = self._settings.value(key)
        if value is None:
            return default
        return str(value)

    # -- UI construction ------------------------------------------------
    def _build_ui(self) -> None:
        central = QtWidgets.QWidget(self)
        layout = QtWidgets.QHBoxLayout(central)
        splitter = QtWidgets.QSplitter(Qt.Orientation.Horizontal)
        layout.addWidget(splitter)

        left_scroll = QtWidgets.QScrollArea()
        left_scroll.setWidgetResizable(True)
        left_scroll.setMinimumWidth(520)
        left_widget = QtWidgets.QWidget()
        left_layout = QtWidgets.QVBoxLayout(left_widget)
        left_layout.addWidget(self._build_server_group())
        left_layout.addWidget(self._build_waveform_group())
        left_layout.addWidget(self._build_receiver_group())
        left_layout.addWidget(self._build_antenna_group())
        left_layout.addWidget(self._build_scene_group())
        left_layout.addStretch(1)
        left_scroll.setWidget(left_widget)
        splitter.addWidget(left_scroll)

        tabs = QtWidgets.QTabWidget()
        tabs.addTab(self._build_live_tab(), "Live streams")
        tabs.addTab(self._build_detection_tab(), "Range / Doppler")
        splitter.addWidget(tabs)
        splitter.setStretchFactor(1, 1)
        self.setCentralWidget(central)
        self.statusBar().showMessage(
            f"Ready ({QT_API} {QT_VERSION})"
        )

    def _build_server_group(self) -> QtWidgets.QGroupBox:
        group = QtWidgets.QGroupBox("Stream server")
        form = QtWidgets.QFormLayout(group)
        self.rfpll_endpoint_edit = QtWidgets.QLineEdit()
        self.adc_endpoint_edit = QtWidgets.QLineEdit()
        form.addRow("RFPLL endpoint", self.rfpll_endpoint_edit)
        form.addRow("ADC endpoint", self.adc_endpoint_edit)
        buttons = QtWidgets.QHBoxLayout()
        self.start_button = QtWidgets.QPushButton("Start server")
        self.stop_button = QtWidgets.QPushButton("Stop")
        self.stop_button.setEnabled(False)
        buttons.addWidget(self.start_button)
        buttons.addWidget(self.stop_button)
        buttons.addStretch(1)
        form.addRow(buttons)
        self.server_state_label = QtWidgets.QLabel("Stopped")
        self.server_state_label.setWordWrap(True)
        form.addRow("State", self.server_state_label)
        self.qemu_args_edit = QtWidgets.QPlainTextEdit()
        self.qemu_args_edit.setReadOnly(True)
        self.qemu_args_edit.setMaximumHeight(74)
        self.qemu_args_edit.setPlaceholderText(
            "QEMU -global arguments appear here when the server starts"
        )
        form.addRow("QEMU flags", self.qemu_args_edit)
        self.copy_qemu_button = QtWidgets.QPushButton("Copy QEMU flags")
        form.addRow(self.copy_qemu_button)
        return group

    def _build_waveform_group(self) -> QtWidgets.QGroupBox:
        group = QtWidgets.QGroupBox("RFPLL waveform and time sync")
        form = QtWidgets.QFormLayout(group)
        self.f_ref_spin = QtWidgets.QDoubleSpinBox()
        self.f_ref_spin.setRange(1.0, 1000.0)
        self.f_ref_spin.setDecimals(3)
        self.f_ref_spin.setSuffix(" MHz")
        self.f_ref_spin.setValue(40.0)
        self.int_spin = QtWidgets.QSpinBox()
        self.int_spin.setRange(0, (1 << 12) - 1)
        self.frac_spin = QtWidgets.QSpinBox()
        self.frac_spin.setRange(0, (1 << 25) - 1)
        self.dev_spin = QtWidgets.QSpinBox()
        self.dev_spin.setRange(-(1 << 31), (1 << 31) - 1)
        self.dev_spin.setSingleStep(1024)
        self.step_spin = QtWidgets.QSpinBox()
        self.step_spin.setRange(0, (1 << 20) - 1)
        self.ramp_check = QtWidgets.QCheckBox("RAMP_ON")
        self.use_plan_check = QtWidgets.QCheckBox(
            "Use programmed RFPLL plan to predict future dividers"
        )
        self.use_plan_check.setChecked(True)
        self.batch_spin = QtWidgets.QSpinBox()
        self.batch_spin.setRange(1, 1024)
        self.batch_spin.setValue(256)
        form.addRow("f_ref", self.f_ref_spin)
        form.addRow("INT_VALUE", self.int_spin)
        form.addRow("FRAC_VALUE", self.frac_spin)
        form.addRow("DEVIATION0_WORD", self.dev_spin)
        form.addRow("STEP0_WORD", self.step_spin)
        form.addRow(self.ramp_check)
        form.addRow(self.use_plan_check)
        form.addRow("RFPLL batch-size", self.batch_spin)
        self.waveform_info_label = QtWidgets.QLabel()
        self.waveform_info_label.setWordWrap(True)
        form.addRow(self.waveform_info_label)
        return group

    def _build_receiver_group(self) -> QtWidgets.QGroupBox:
        group = QtWidgets.QGroupBox("RF link budget, receiver and ADC")
        form = QtWidgets.QFormLayout(group)

        def double(low: float, high: float, decimals: int, value: float,
                   suffix: str, step: float = 1.0) -> QtWidgets.QDoubleSpinBox:
            widget = QtWidgets.QDoubleSpinBox()
            widget.setRange(low, high)
            widget.setDecimals(decimals)
            widget.setValue(value)
            widget.setSuffix(suffix)
            widget.setSingleStep(step)
            return widget

        self.tx_power_spin = double(-60.0, 60.0, 2, 10.0, " dBm")
        self.chain_gain_spin = double(-60.0, 220.0, 2, 70.0, " dB")
        self.system_loss_spin = double(0.0, 120.0, 2, 0.0, " dB")
        self.nf_spin = double(0.0, 80.0, 2, 10.0, " dB")
        self.bw_spin = double(0.001, 1000.0, 3, 5.0, " MHz")
        self.noise_check = QtWidgets.QCheckBox("Enable receiver noise")
        self.noise_check.setChecked(True)
        self.seed_spin = QtWidgets.QSpinBox()
        self.seed_spin.setRange(0, (1 << 31) - 1)
        self.seed_spin.setValue(1234)
        self.vref_spin = double(1000.0, 10_000_000.0, 0, 1_200_000.0, " uV", 10.0)
        self.bias_half_check = QtWidgets.QCheckBox("Bias = Vref / 2")
        self.bias_half_check.setChecked(True)
        self.bias_spin = double(0.0, 10_000_000.0, 0, 600_000.0, " uV", 10.0)
        self.bias_spin.setEnabled(False)
        form.addRow("TX power", self.tx_power_spin)
        form.addRow("Chain voltage gain", self.chain_gain_spin)
        form.addRow("System loss", self.system_loss_spin)
        form.addRow("Noise figure", self.nf_spin)
        form.addRow("Noise bandwidth", self.bw_spin)
        form.addRow(self.noise_check)
        form.addRow("Noise seed", self.seed_spin)
        form.addRow("ADC Vref", self.vref_spin)
        form.addRow(self.bias_half_check)
        form.addRow("ADC bias", self.bias_spin)
        return group

    def _build_antenna_group(self) -> QtWidgets.QGroupBox:
        group = QtWidgets.QGroupBox("Antennas (extensible array)")
        layout = QtWidgets.QVBoxLayout(group)
        self.antennas_table = QtWidgets.QTableWidget(0, 7)
        self.antennas_table.setHorizontalHeaderLabels(
            ["Role", "Name", "X (m)", "Y (m)", "Z (m)", "Gain (dBi)",
             "Phase (deg)"]
        )
        self.antennas_table.setSelectionBehavior(
            QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows
        )
        self.antennas_table.horizontalHeader().setSectionResizeMode(
            QtWidgets.QHeaderView.ResizeMode.Stretch
        )
        self.antennas_table.setMinimumHeight(90)
        layout.addWidget(self.antennas_table)
        buttons = QtWidgets.QHBoxLayout()
        self.add_tx_button = QtWidgets.QPushButton("Add TX")
        self.add_rx_button = QtWidgets.QPushButton("Add RX")
        self.remove_antenna_button = QtWidgets.QPushButton("Remove selected")
        buttons.addWidget(self.add_tx_button)
        buttons.addWidget(self.add_rx_button)
        buttons.addWidget(self.remove_antenna_button)
        buttons.addStretch(1)
        layout.addLayout(buttons)
        channel_layout = QtWidgets.QHBoxLayout()
        channel_layout.addWidget(QtWidgets.QLabel("ADC channel TX index"))
        self.tx_channel_spin = QtWidgets.QSpinBox()
        self.tx_channel_spin.setRange(0, 0)
        channel_layout.addWidget(self.tx_channel_spin)
        channel_layout.addWidget(QtWidgets.QLabel("RX index"))
        self.rx_channel_spin = QtWidgets.QSpinBox()
        self.rx_channel_spin.setRange(0, 0)
        channel_layout.addWidget(self.rx_channel_spin)
        channel_layout.addStretch(1)
        layout.addLayout(channel_layout)
        return group

    def _build_scene_group(self) -> QtWidgets.QGroupBox:
        group = QtWidgets.QGroupBox("Scene: moving targets and static clutter")
        layout = QtWidgets.QVBoxLayout(group)
        self.scene_table = QtWidgets.QTableWidget(0, 11)
        self.scene_table.setHorizontalHeaderLabels(
            ["On", "Name", "Kind", "X", "Y", "Z", "Vx", "Vy", "Vz",
             "RCS (m2)", "Phase (deg)"]
        )
        self.scene_table.setSelectionBehavior(
            QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows
        )
        self.scene_table.horizontalHeader().setSectionResizeMode(
            QtWidgets.QHeaderView.ResizeMode.Stretch
        )
        self.scene_table.setMinimumHeight(120)
        layout.addWidget(self.scene_table)
        buttons = QtWidgets.QHBoxLayout()
        self.add_target_button = QtWidgets.QPushButton("Add target")
        self.add_clutter_button = QtWidgets.QPushButton("Add clutter")
        self.remove_scene_button = QtWidgets.QPushButton("Remove selected")
        buttons.addWidget(self.add_target_button)
        buttons.addWidget(self.add_clutter_button)
        buttons.addWidget(self.remove_scene_button)
        buttons.addStretch(1)
        layout.addLayout(buttons)
        return group

    def _build_live_tab(self) -> QtWidgets.QWidget:
        widget = QtWidgets.QWidget()
        layout = QtWidgets.QVBoxLayout(widget)
        status_group = QtWidgets.QGroupBox("Stream status")
        status_form = QtWidgets.QFormLayout(status_group)
        self.rfpll_status_label = QtWidgets.QLabel("not connected")
        self.adc_status_label = QtWidgets.QLabel("not connected")
        self.rfpll_stats_label = QtWidgets.QLabel("no samples")
        self.adc_stats_label = QtWidgets.QLabel("no samples")
        self.errors_label = QtWidgets.QLabel("none")
        for label in (self.rfpll_status_label, self.adc_status_label,
                      self.rfpll_stats_label, self.adc_stats_label,
                      self.errors_label):
            label.setWordWrap(True)
            label.setTextInteractionFlags(
                Qt.TextInteractionFlag.TextSelectableByMouse
            )
        status_form.addRow("RFPLL stream", self.rfpll_status_label)
        status_form.addRow("RFPLL stats", self.rfpll_stats_label)
        status_form.addRow("ADC stream", self.adc_status_label)
        status_form.addRow("ADC stats", self.adc_stats_label)
        status_form.addRow("Errors", self.errors_label)
        layout.addWidget(status_group)
        self.rf_plot = PlotWidget()
        self.rf_plot.set_series([], [], title="LO frequency trace")
        layout.addWidget(self.rf_plot, 1)
        self.if_plot = PlotWidget()
        self.if_plot.set_series([], [], title="Last ADC batch")
        layout.addWidget(self.if_plot, 1)
        return widget

    def _build_detection_tab(self) -> QtWidgets.QWidget:
        widget = QtWidgets.QWidget()
        layout = QtWidgets.QVBoxLayout(widget)
        controls = QtWidgets.QHBoxLayout()
        controls.addWidget(QtWidgets.QLabel("Chirps"))
        self.chirps_spin = QtWidgets.QSpinBox()
        self.chirps_spin.setRange(2, 1024)
        self.chirps_spin.setValue(64)
        controls.addWidget(self.chirps_spin)
        controls.addWidget(QtWidgets.QLabel("Samples/chirp"))
        self.samples_spin = QtWidgets.QSpinBox()
        self.samples_spin.setRange(4, 4096)
        self.samples_spin.setValue(64)
        controls.addWidget(self.samples_spin)
        controls.addWidget(QtWidgets.QLabel("Sample rate"))
        self.rate_spin = QtWidgets.QDoubleSpinBox()
        self.rate_spin.setRange(0.001, 200.0)
        self.rate_spin.setDecimals(3)
        self.rate_spin.setValue(10.0)
        self.rate_spin.setSuffix(" MHz")
        controls.addWidget(self.rate_spin)
        self.simulate_button = QtWidgets.QPushButton("Run synthetic capture")
        controls.addWidget(self.simulate_button)
        controls.addStretch(1)
        layout.addLayout(controls)
        self.acquisition_info_label = QtWidgets.QLabel(
            "Synthetic capture evaluates the same RF/RX model without QEMU."
        )
        self.acquisition_info_label.setWordWrap(True)
        layout.addWidget(self.acquisition_info_label)
        self.rd_heatmap = HeatmapWidget()
        layout.addWidget(self.rd_heatmap, 1)
        self.detection_text = QtWidgets.QPlainTextEdit()
        self.detection_text.setReadOnly(True)
        self.detection_text.setMaximumHeight(170)
        self.detection_text.setPlaceholderText(
            "Detections appear here after a synthetic capture"
        )
        layout.addWidget(self.detection_text)
        return widget

    def _build_menus(self) -> None:
        file_menu = self.menuBar().addMenu("&File")
        load_action = QtGui.QAction("&Load configuration...", self)
        load_action.triggered.connect(self.load_config_dialog)
        file_menu.addAction(load_action)
        save_action = QtGui.QAction("&Save configuration...", self)
        save_action.triggered.connect(self.save_config_dialog)
        file_menu.addAction(save_action)
        file_menu.addSeparator()
        exit_action = QtGui.QAction("E&xit", self)
        exit_action.triggered.connect(self.close)
        file_menu.addAction(exit_action)
        sim_menu = self.menuBar().addMenu("&Simulation")
        run_action = QtGui.QAction("Run synthetic capture", self)
        run_action.triggered.connect(self.run_synthetic)
        sim_menu.addAction(run_action)
        help_menu = self.menuBar().addMenu("&Help")
        about_action = QtGui.QAction("&About", self)
        about_action.triggered.connect(self.show_about)
        help_menu.addAction(about_action)

    def _connect_signals(self) -> None:
        self.start_button.clicked.connect(self.start_server)
        self.stop_button.clicked.connect(self.stop_server)
        self.copy_qemu_button.clicked.connect(self.copy_qemu_flags)
        self.add_tx_button.clicked.connect(lambda: self.add_antenna("tx"))
        self.add_rx_button.clicked.connect(lambda: self.add_antenna("rx"))
        self.remove_antenna_button.clicked.connect(self.remove_antenna)
        self.add_target_button.clicked.connect(lambda: self.add_scatterer("target"))
        self.add_clutter_button.clicked.connect(lambda: self.add_scatterer("clutter"))
        self.remove_scene_button.clicked.connect(self.remove_scatterer)
        self.simulate_button.clicked.connect(self.run_synthetic)
        self.bias_half_check.toggled.connect(self._update_bias_controls)
        for widget in (
            self.f_ref_spin, self.int_spin, self.frac_spin, self.dev_spin,
            self.step_spin, self.batch_spin,
        ):
            widget.valueChanged.connect(self._update_waveform_info)
        self.ramp_check.toggled.connect(self._update_waveform_info)
        self.use_plan_check.toggled.connect(self._update_waveform_info)
        self.antennas_table.itemChanged.connect(
            lambda _item: self._update_channel_ranges()
        )

    # -- table helpers --------------------------------------------------
    @staticmethod
    def _table_text(table: QtWidgets.QTableWidget, row: int,
                    column: int) -> str:
        item = table.item(row, column)
        return item.text().strip() if item is not None else ""

    @staticmethod
    def _set_item(table: QtWidgets.QTableWidget, row: int, column: int,
                  text: object, *, checkable: bool = False,
                  checked: bool = False) -> None:
        item = QtWidgets.QTableWidgetItem(str(text))
        if checkable:
            item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            item.setCheckState(
                Qt.CheckState.Checked if checked else Qt.CheckState.Unchecked
            )
        table.setItem(row, column, item)

    def _insert_antenna_row(self, role: str, name: str, position, gain_dbi: float,
                            phase_deg: float) -> None:
        table = self.antennas_table
        row = table.rowCount()
        table.insertRow(row)
        values = [role, name, *position, gain_dbi, phase_deg]
        for column, value in enumerate(values):
            self._set_item(table, row, column, value)

    def _insert_scene_row(self, scatterer: PointScatterer) -> None:
        table = self.scene_table
        row = table.rowCount()
        table.insertRow(row)
        values = [
            scatterer.name, scatterer.kind,
            *scatterer.position_m, *scatterer.velocity_mps,
            scatterer.rcs_m2, scatterer.phase_deg,
        ]
        self._set_item(table, row, 0, "", checkable=True,
                       checked=scatterer.enabled)
        for column, value in enumerate(values, start=1):
            self._set_item(table, row, column, value)

    def add_antenna(self, role: str) -> None:
        count = 0
        for row in range(self.antennas_table.rowCount()):
            if self._table_text(self.antennas_table, row, 0).lower() == role:
                count += 1
        name = f"{role.upper()}{count}"
        self._insert_antenna_row(role, name, (0.0, 0.0, 0.0), 6.0, 0.0)
        self._update_channel_ranges()

    def remove_antenna(self) -> None:
        rows = sorted({index.row() for index in
                       self.antennas_table.selectedIndexes()}, reverse=True)
        for row in rows:
            self.antennas_table.removeRow(row)
        self._update_channel_ranges()

    def add_scatterer(self, kind: str) -> None:
        count = 1
        while True:
            name = f"{kind.title()}{count}"
            existing = {
                self._table_text(self.scene_table, row, 1)
                for row in range(self.scene_table.rowCount())
            }
            if name not in existing:
                break
            count += 1
        scatterer = PointScatterer(
            name=name,
            position_m=(10.0, 0.0, 0.0),
            velocity_mps=(0.0, 0.0, 0.0),
            rcs_m2=1.0,
            kind=kind,
        )
        self._insert_scene_row(scatterer)

    def remove_scatterer(self) -> None:
        rows = sorted({index.row() for index in
                       self.scene_table.selectedIndexes()}, reverse=True)
        for row in rows:
            self.scene_table.removeRow(row)

    def _update_channel_ranges(self) -> None:
        counts = {"tx": 0, "rx": 0}
        for row in range(self.antennas_table.rowCount()):
            role = self._table_text(self.antennas_table, row, 0).lower()
            if role in counts:
                counts[role] += 1
        self.tx_channel_spin.setMaximum(max(0, counts["tx"] - 1))
        self.rx_channel_spin.setMaximum(max(0, counts["rx"] - 1))

    # -- controls <-> configuration ------------------------------------
    def _waveform_from_controls(self) -> WaveformConfig:
        return WaveformConfig(
            f_ref_hz=self.f_ref_spin.value() * 1e6,
            int_value=self.int_spin.value(),
            frac_value=self.frac_spin.value(),
            deviation_word=self.dev_spin.value(),
            step_word=self.step_spin.value(),
            ramp_on=self.ramp_check.isChecked(),
            use_plan_for_prediction=self.use_plan_check.isChecked(),
            pll_batch_size=self.batch_spin.value(),
        )

    def _receiver_from_controls(self) -> ReceiverConfig:
        return ReceiverConfig(
            tx_power_dbm=self.tx_power_spin.value(),
            chain_gain_db=self.chain_gain_spin.value(),
            system_loss_db=self.system_loss_spin.value(),
            noise_figure_db=self.nf_spin.value(),
            noise_bandwidth_hz=self.bw_spin.value() * 1e6,
            noise_enabled=self.noise_check.isChecked(),
            seed=self.seed_spin.value(),
            vref_uv=self.vref_spin.value(),
            bias_uv=None if self.bias_half_check.isChecked()
            else self.bias_spin.value(),
        )

    @staticmethod
    def _table_float(table: QtWidgets.QTableWidget, row: int, column: int,
                     label: str) -> float:
        text = MainWindow._table_text(table, row, column)
        try:
            value = float(text)
        except ValueError as exc:
            raise ConfigError(
                f"{label} in table row {row + 1} is not a number: {text!r}"
            ) from exc
        if not math.isfinite(value):
            raise ConfigError(f"{label} in table row {row + 1} is not finite")
        return value

    def _antennas_from_controls(self) -> tuple[tuple[AntennaElement, ...],
                                               tuple[AntennaElement, ...]]:
        tx: list[AntennaElement] = []
        rx: list[AntennaElement] = []
        table = self.antennas_table
        for row in range(table.rowCount()):
            texts = [self._table_text(table, row, column)
                     for column in range(table.columnCount())]
            if not any(texts):
                continue
            role = texts[0].lower()
            if role not in ("tx", "rx"):
                raise ConfigError(
                    f"antenna row {row + 1}: role must be 'tx' or 'rx', "
                    f"got {texts[0]!r}"
                )
            name = texts[1] or f"{role.upper()}{row}"
            position = (
                self._table_float(table, row, 2, "antenna X"),
                self._table_float(table, row, 3, "antenna Y"),
                self._table_float(table, row, 4, "antenna Z"),
            )
            gain = self._table_float(table, row, 5, "antenna gain")
            phase = self._table_float(table, row, 6, "antenna phase")
            element = AntennaElement(
                name=name, position_m=position, gain_dbi=gain,
                phase_deg=phase,
            )
            (tx if role == "tx" else rx).append(element)
        return tuple(tx), tuple(rx)

    def _scatterers_from_controls(self) -> tuple[PointScatterer, ...]:
        scatterers: list[PointScatterer] = []
        table = self.scene_table
        for row in range(table.rowCount()):
            name = self._table_text(table, row, 1)
            if not name:
                continue
            enabled_item = table.item(row, 0)
            enabled = bool(
                enabled_item is not None
                and enabled_item.checkState() == Qt.CheckState.Checked
            )
            kind = self._table_text(table, row, 2).lower() or "target"
            position = (
                self._table_float(table, row, 3, "target X"),
                self._table_float(table, row, 4, "target Y"),
                self._table_float(table, row, 5, "target Z"),
            )
            velocity = (
                self._table_float(table, row, 6, "target Vx"),
                self._table_float(table, row, 7, "target Vy"),
                self._table_float(table, row, 8, "target Vz"),
            )
            rcs = self._table_float(table, row, 9, "target RCS")
            phase = self._table_float(table, row, 10, "target phase")
            scatterers.append(PointScatterer(
                name=name, position_m=position, velocity_mps=velocity,
                rcs_m2=rcs, phase_deg=phase, kind=kind, enabled=enabled,
            ))
        return tuple(scatterers)

    def config_from_controls(self) -> SimulationConfig:
        tx, rx = self._antennas_from_controls()
        return SimulationConfig(
            waveform=self._waveform_from_controls(),
            receiver=self._receiver_from_controls(),
            tx_antennas=tx,
            rx_antennas=rx,
            scatterers=self._scatterers_from_controls(),
            channel_tx=self.tx_channel_spin.value(),
            channel_rx=self.rx_channel_spin.value(),
        )

    def _apply_config_to_controls(self, config: SimulationConfig) -> None:
        self._updating = True
        try:
            waveform = config.waveform
            self.f_ref_spin.setValue(waveform.f_ref_hz / 1e6)
            self.int_spin.setValue(waveform.int_value)
            self.frac_spin.setValue(waveform.frac_value)
            self.dev_spin.setValue(waveform.deviation_word)
            self.step_spin.setValue(waveform.step_word)
            self.ramp_check.setChecked(waveform.ramp_on)
            self.use_plan_check.setChecked(waveform.use_plan_for_prediction)
            self.batch_spin.setValue(waveform.pll_batch_size)
            receiver = config.receiver
            self.tx_power_spin.setValue(receiver.tx_power_dbm)
            self.chain_gain_spin.setValue(receiver.chain_gain_db)
            self.system_loss_spin.setValue(receiver.system_loss_db)
            self.nf_spin.setValue(receiver.noise_figure_db)
            self.bw_spin.setValue(receiver.noise_bandwidth_hz / 1e6)
            self.noise_check.setChecked(receiver.noise_enabled)
            self.seed_spin.setValue(receiver.seed)
            self.vref_spin.setValue(receiver.vref_uv)
            self.bias_half_check.setChecked(receiver.bias_uv is None)
            if receiver.bias_uv is not None:
                self.bias_spin.setValue(receiver.bias_uv)
            else:
                self.bias_spin.setValue(receiver.effective_bias_uv)
            self._update_bias_controls()

            self.antennas_table.setRowCount(0)
            for element in config.tx_antennas:
                self._insert_antenna_row("tx", element.name,
                                         element.position_m, element.gain_dbi,
                                         element.phase_deg)
            for element in config.rx_antennas:
                self._insert_antenna_row("rx", element.name,
                                         element.position_m, element.gain_dbi,
                                         element.phase_deg)
            self._update_channel_ranges()
            self.tx_channel_spin.setValue(config.channel_tx)
            self.rx_channel_spin.setValue(config.channel_rx)

            self.scene_table.setRowCount(0)
            for scatterer in config.scatterers:
                self._insert_scene_row(scatterer)
        finally:
            self._updating = False
        self._update_waveform_info()

    def _update_bias_controls(self, *_args: object) -> None:
        self.bias_spin.setEnabled(not self.bias_half_check.isChecked())
        if self.bias_half_check.isChecked():
            self.bias_spin.setValue(self.vref_spin.value() / 2.0)

    def _update_waveform_info(self, *_args: object) -> None:
        if self._updating:
            return
        try:
            waveform = self._waveform_from_controls()
        except ConfigError as exc:
            self.waveform_info_label.setText(f"Invalid waveform: {exc}")
            return
        self.waveform_info_label.setText(
            f"VCO {waveform.start_frequency_hz / 1e9:.9f} .. "
            f"{waveform.stop_frequency_hz / 1e9:.9f} GHz, "
            f"span {waveform.span_hz / 1e6:.3f} MHz over "
            f"{waveform.pattern_length} cycles\n"
            f"chirp {waveform.chirp_duration_ns / 1e3:.3f} us, "
            f"slope {waveform.slope_hz_per_s / 1e12:.4f} MHz/us, "
            f"holdover {waveform.rf_holdover_ns} ns"
        )

    # -- server lifecycle ----------------------------------------------
    def _update_qemu_preview(self) -> None:
        if self._server is not None:
            self.qemu_args_edit.setPlainText(
                self._server.qemu_argument_string()
            )
            return
        try:
            batch = self._waveform_from_controls().pll_batch_size
        except ConfigError:
            batch = self.batch_spin.value()
        rfpll = self.rfpll_endpoint_edit.text().strip()
        adc = self.adc_endpoint_edit.text().strip()
        self.qemu_args_edit.setPlainText(
            f"-global tasman-rfpll.model={rfpll}\n"
            f"-global tasman-rfpll.batch-size={batch}\n"
            f"-global tasman-adc.stimulus={adc}"
        )

    def start_server(self) -> bool:
        if self._server is not None:
            return True
        try:
            config = self.config_from_controls()
        except ConfigError as exc:
            self._error("Invalid configuration", str(exc))
            return False
        rfpll = self.rfpll_endpoint_edit.text().strip() or DEFAULT_RFPLL_ENDPOINT
        adc = self.adc_endpoint_edit.text().strip() or DEFAULT_ADC_ENDPOINT
        try:
            server = RadarStreamServer(
                config, rfpll_endpoint=rfpll, adc_endpoint=adc
            )
            server.start()
        except Exception as exc:
            self._error("Cannot start stream server", str(exc))
            return False
        self._server = server
        self.rfpll_endpoint_edit.setText(server.rfpll_endpoint)
        self.adc_endpoint_edit.setText(server.adc_endpoint)
        self._update_qemu_preview()
        self.start_button.setEnabled(False)
        self.stop_button.setEnabled(True)
        self.server_state_label.setText(
            f"Listening: RFPLL {server.rfpll_endpoint}, "
            f"ADC {server.adc_endpoint}"
        )
        self.statusBar().showMessage("Stream server started")
        return True

    def stop_server(self) -> None:
        server = self._server
        if server is None:
            return
        server.stop()
        self._server = None
        self.start_button.setEnabled(True)
        self.stop_button.setEnabled(False)
        self.server_state_label.setText("Stopped")
        self.statusBar().showMessage("Stream server stopped")

    def copy_qemu_flags(self) -> None:
        text = self.qemu_args_edit.toPlainText()
        QtWidgets.QApplication.clipboard().setText(text)
        self.statusBar().showMessage("QEMU flags copied to clipboard")

    # -- live status ----------------------------------------------------
    def _refresh_live(self) -> None:
        server = self._server
        if server is None:
            self.rfpll_status_label.setText("not connected (server stopped)")
            self.adc_status_label.setText("not connected (server stopped)")
            return
        snapshot = server.stats_snapshot()
        rf_state = ("connected " + snapshot["rfpll_peer"]
                    if snapshot["rfpll_connected"] else "waiting for QEMU")
        adc_state = ("connected " + snapshot["adc_peer"]
                     if snapshot["adc_connected"] else "waiting for QEMU")
        self.rfpll_status_label.setText(
            f"{rf_state} @ {snapshot['rfpll_endpoint']}"
        )
        self.adc_status_label.setText(
            f"{adc_state} @ {snapshot['adc_endpoint']}"
        )
        last_t = snapshot["rfpll_last_t_ns"]
        last_t_text = f"{last_t / 1e3:.3f} us" if last_t is not None else "-"
        last_freq = snapshot["rfpll_last_freq_hz"]
        last_freq_text = (
            f"{last_freq / 1e9:.9f} GHz" if last_freq is not None else "-"
        )
        self.rfpll_stats_label.setText(
            f"{snapshot['rfpll_samples']} samples in "
            f"{snapshot['rfpll_batches']} batches, sequence "
            f"{snapshot['rfpll_last_seq']}, newest timestamp {last_t_text}, "
            f"LO {last_freq_text}, pattern corrections "
            f"{snapshot['rfpll_corrections']}, segments "
            f"{snapshot['rfpll_segments']}, gaps "
            f"{snapshot['rfpll_gaps']}"
        )
        adc_last_t = snapshot["adc_last_t_ns"]
        adc_last_text = (
            f"{adc_last_t / 1e3:.3f} us" if adc_last_t is not None else "-"
        )
        self.adc_stats_label.setText(
            f"{snapshot['adc_samples']} samples in "
            f"{snapshot['adc_batches']} batches, sequence "
            f"{snapshot['adc_last_seq']}, newest timestamp {adc_last_text}, "
            f"LO on for last batch: {snapshot['adc_last_rf_on']}, "
            f"max |IF| {snapshot['adc_last_max_if_uv'] / 1e3:.3f} mV, "
            f"clip-bound {snapshot['adc_last_clipped']}, extrapolated "
            f"{snapshot['adc_predicted_samples']} samples"
        )
        errors = snapshot["errors"]
        if errors:
            self.errors_label.setText(
                f"{errors} error(s); last: {snapshot['last_error']}"
            )
        else:
            self.errors_label.setText("none")

        trace = snapshot["rf_trace"]
        if trace:
            newest = trace[-1][0]
            waveform = server.config.waveform
            f_ref = waveform.f_ref_hz
            xs = [(t - newest) / 1e3 for t, _ in trace]
            ys = [divider * f_ref / (1 << 25) / 1e6 for _, divider in trace]
            self.rf_plot.set_series(
                xs, ys, title="LO frequency trace from TRFP",
                xlabel="time relative to newest divider (us)",
                ylabel="LO (MHz)",
            )
        timestamps = snapshot["adc_last_timestamps_ns"]
        values = snapshot["adc_last_values_uv"]
        if timestamps and values:
            bias = server.config.receiver.effective_bias_uv
            t0 = timestamps[0]
            xs = [(t - t0) / 1e3 for t in timestamps]
            ys = [(value - bias) / 1000.0 for value in values]
            self.if_plot.set_series(
                xs, ys, title="Last ADC batch (bias removed)",
                xlabel="time since batch start (us)",
                ylabel="IF (mV)",
            )

    # -- synthetic capture ---------------------------------------------
    def run_synthetic(self) -> None:
        try:
            config = self.config_from_controls()
            acquisition = simulate_acquisition(
                config,
                chirps=self.chirps_spin.value(),
                samples_per_chirp=self.samples_spin.value(),
                sample_rate_hz=self.rate_spin.value() * 1e6,
            )
        except (ConfigError, ValueError) as exc:
            self._error("Cannot run synthetic capture", str(exc))
            return
        self._show_acquisition(acquisition)

    def _show_acquisition(self, acquisition: Acquisition) -> None:
        self.acquisition_info_label.setText(
            f"range resolution {acquisition.range_resolution_m:.3f} m, "
            f"velocity resolution {acquisition.velocity_resolution_mps:.3f} m/s, "
            f"unambiguous range {acquisition.max_range_m:.2f} m, "
            f"|velocity| <= {acquisition.max_velocity_mps:.2f} m/s; "
            f"quantized={acquisition.quantized}"
        )
        self.rd_heatmap.set_data(
            acquisition.map_db,
            title="Range-Doppler magnitude (dB)",
            xlabel="range (m), left to right",
            ylabel="velocity (m/s), bottom to top",
        )
        self.detection_text.setPlainText(acquisition.summary())
        self.statusBar().showMessage(
            f"{len(acquisition.detections)} detection(s)"
        )

    # -- dialogs / settings --------------------------------------------
    def load_config_dialog(self) -> None:
        path, _ = QtWidgets.QFileDialog.getOpenFileName(
            self, "Load radar configuration", "",
            "JSON configuration (*.json);;All files (*)",
        )
        if not path:
            return
        try:
            config = load_config(path)
        except ConfigError as exc:
            self._error("Cannot load configuration", str(exc))
            return
        self._apply_config_to_controls(config)
        self._update_qemu_preview()
        self.statusBar().showMessage(f"Loaded {path}")

    def save_config_dialog(self) -> None:
        try:
            config = self.config_from_controls()
        except ConfigError as exc:
            self._error("Invalid configuration", str(exc))
            return
        path, _ = QtWidgets.QFileDialog.getSaveFileName(
            self, "Save radar configuration", "radar.json",
            "JSON configuration (*.json);;All files (*)",
        )
        if not path:
            return
        try:
            save_config(path, config)
        except OSError as exc:
            self._error("Cannot save configuration", str(exc))
            return
        self.statusBar().showMessage(f"Saved {path}")

    def show_about(self) -> None:
        QtWidgets.QMessageBox.about(
            self, "About",
            f"{WINDOW_TITLE} {__version__}\n\n"
            "Models the RF ambience around the Tasman SoC for FMCW radar "
            "detection: RFPLL-driven LO phase, extensible antennas, moving "
            "targets and clutter, radar-equation-scaled RX mixing and ADC "
            "voltage generation on the QEMU virtual clock.\n\n"
            f"Qt binding: {QT_API} {QT_VERSION}",
        )

    def _error(self, title: str, message: str) -> None:
        QtWidgets.QMessageBox.warning(self, title, message)
        self.statusBar().showMessage(f"{title}: {message}")

    def closeEvent(self, event: QtGui.QCloseEvent) -> None:  # noqa: N802
        if self._closing:
            event.accept()
            return
        self._closing = True
        self._timer.stop()
        self.stop_server()
        self._settings.setValue(
            "server/rfpll_endpoint",
            self.rfpll_endpoint_edit.text().strip(),
        )
        self._settings.setValue(
            "server/adc_endpoint", self.adc_endpoint_edit.text().strip()
        )
        self._settings.sync()
        event.accept()
        super().closeEvent(event)


__all__ = ["HeatmapWidget", "MainWindow", "PlotWidget"]
