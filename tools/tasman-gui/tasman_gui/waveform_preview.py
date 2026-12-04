# SPDX-License-Identifier: GPL-2.0-or-later
"""A small QPainter preview of the configured ADC stimulus waveform."""

from __future__ import annotations

import math

from .qtcompat import Qt, QtCore, QtGui, QtWidgets
from .stimulus import Waveform


class WaveformPreview(QtWidgets.QWidget):
    """Draw two periods (or 1 ms for DC) of the current waveform."""

    def __init__(self, parent: QtWidgets.QWidget | None = None) -> None:
        super().__init__(parent)
        self._waveform = Waveform(
            shape="dc", frequency_hz=0.0, amplitude_uv=0.0, offset_uv=600_000.0
        )
        self.setMinimumHeight(140)
        self.setSizePolicy(
            QtWidgets.QSizePolicy.Policy.Expanding,
            QtWidgets.QSizePolicy.Policy.Fixed,
        )
        self.setToolTip(
            "Preview of the waveform that will be served to the Tasman ADC"
        )

    def set_waveform(self, waveform: Waveform) -> None:
        self._waveform = waveform
        self.update()

    def waveform(self) -> Waveform:
        return self._waveform

    def paintEvent(self, event: QtGui.QPaintEvent) -> None:  # noqa: N802
        del event
        painter = QtGui.QPainter(self)
        painter.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing, True)
        palette = self.palette()
        painter.fillRect(self.rect(), palette.color(QtGui.QPalette.ColorRole.Base))

        outer = self.rect().adjusted(8, 8, -8, -24)
        label_width = 64
        plot = outer.adjusted(label_width, 0, 0, 0)
        if plot.width() < 40 or plot.height() < 30:
            return

        waveform = self._waveform
        center = waveform.offset_uv
        span = waveform.amplitude_uv + waveform.noise_uv
        if waveform.shape == "dc" or span <= 0:
            span = max(span, 100_000.0)
            y_min = center - span
            y_max = center + span
        else:
            y_min = center - span * 1.1
            y_max = center + span * 1.1
        if math.isclose(y_min, y_max):
            y_min -= 1.0
            y_max += 1.0

        if waveform.frequency_hz > 0 and waveform.shape != "dc":
            period_ns = 1e9 / waveform.frequency_hz
            t_max = period_ns * 2.0
            time_caption = (
                f"2 periods, {waveform.frequency_hz / 1000.0:.3g} kHz"
            )
        else:
            t_max = 1_000_000.0
            time_caption = "1 ms window"

        # Background grid.
        grid_pen = QtGui.QPen(
            palette.color(QtGui.QPalette.ColorRole.Mid), 1
        )
        grid_pen.setStyle(Qt.PenStyle.DotLine)
        painter.setPen(grid_pen)
        for index in range(5):
            y = plot.top() + plot.height() * index / 4
            painter.drawLine(
                QtCore.QPointF(plot.left(), y),
                QtCore.QPointF(plot.right(), y),
            )
        for index in range(5):
            x = plot.left() + plot.width() * index / 4
            painter.drawLine(
                QtCore.QPointF(x, plot.top()),
                QtCore.QPointF(x, plot.bottom()),
            )

        # Y-axis labels in millivolts.
        text_pen = QtGui.QPen(palette.color(QtGui.QPalette.ColorRole.Text))
        painter.setPen(text_pen)
        font = painter.font()
        font.setPointSizeF(max(7.5, font.pointSizeF() - 1.0))
        painter.setFont(font)
        metrics = QtGui.QFontMetrics(font)
        for index in range(5):
            value_mv = (y_max - (y_max - y_min) * index / 4) / 1000.0
            y = plot.top() + plot.height() * index / 4
            painter.drawText(
                QtCore.QRectF(
                    outer.left(),
                    y - metrics.height() / 2.0,
                    label_width - 6,
                    metrics.height(),
                ),
                int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter),
                f"{value_mv:.0f}",
            )

        # Waveform trace.
        points: list[QtCore.QPointF] = []
        sample_count = max(120, min(800, int(plot.width())))
        for index in range(sample_count + 1):
            t_ns = t_max * index / sample_count
            voltage = waveform.voltage_float_at(t_ns)
            x = plot.left() + plot.width() * index / sample_count
            y = plot.bottom() - (
                (voltage - y_min) / (y_max - y_min)
            ) * plot.height()
            points.append(QtCore.QPointF(x, y))
        trace_pen = QtGui.QPen(
            palette.color(QtGui.QPalette.ColorRole.Highlight), 2.0
        )
        painter.setPen(trace_pen)
        painter.drawPolyline(QtGui.QPolygonF(points))

        # Captions.
        caption = (
            f"{waveform.shape}  {time_caption}  "
            f"offset {waveform.offset_uv / 1000.0:.1f} mV  "
            f"amplitude {waveform.amplitude_uv / 1000.0:.1f} mV"
        )
        if waveform.noise_uv:
            caption += f"  noise {waveform.noise_uv / 1000.0:.1f} mV"
        painter.setPen(text_pen)
        painter.drawText(
            QtCore.QRectF(
                outer.left(),
                outer.bottom() + 4,
                outer.width(),
                metrics.height() + 4,
            ),
            int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter),
            caption,
        )
