# SPDX-License-Identifier: GPL-2.0-or-later
"""Headless smoke tests for the Qt window (skipped without Qt 6 bindings)."""

from __future__ import annotations

import os
import sys
import tempfile
import unittest
from pathlib import Path

TOOL_DIR = Path(__file__).resolve().parents[1]
if str(TOOL_DIR) not in sys.path:
    sys.path.insert(0, str(TOOL_DIR))

QT_AVAILABLE = True
try:
    from tasman_radar_sim.gui import MainWindow
    from tasman_radar_sim.qtcompat import QApplication, QSettings
except ImportError:
    QT_AVAILABLE = False

from tasman_radar_sim.config import (  # noqa: E402
    PointScatterer,
    default_config,
    save_config,
)


@unittest.skipUnless(QT_AVAILABLE, "PySide6/PyQt6 is not installed")
class GuiSmokeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        try:
            cls.app = QApplication.instance() or QApplication(
                ["tasman-radar-sim-test"]
            )
        except Exception as exc:  # pragma: no cover - platform plugin missing
            raise unittest.SkipTest(f"cannot create QApplication: {exc}")

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.settings = QSettings(
            str(self.root / "settings.ini"), QSettings.Format.IniFormat
        )
        self.window = MainWindow(
            settings=self.settings,
            rfpll_endpoint="tcp:127.0.0.1:0",
            adc_endpoint="tcp:127.0.0.1:0",
        )
        self.window.hide()

    def tearDown(self) -> None:
        self.window.close()
        QApplication.processEvents()
        self.tmp.cleanup()

    def test_window_defaults(self) -> None:
        self.assertIn("FMCW", self.window.windowTitle())
        config = self.window.config_from_controls()
        expected = default_config()
        self.assertEqual(config.waveform, expected.waveform)
        self.assertEqual(config.receiver, expected.receiver)
        self.assertEqual([s.name for s in config.scatterers],
                         ["Car", "Wall"])
        self.assertEqual(len(config.tx_antennas), 1)
        self.assertEqual(len(config.rx_antennas), 1)
        self.assertEqual(config.channel_tx, 0)
        self.assertEqual(config.channel_rx, 0)
        info = self.window.waveform_info_label.text()
        self.assertIn("24.000000000", info)
        self.assertIn("6.400", info)

    def test_waveform_controls_and_validation(self) -> None:
        self.window.int_spin.setValue(500)
        waveform = self.window._waveform_from_controls()
        self.assertEqual(waveform.int_value, 500)
        self.assertAlmostEqual(waveform.start_frequency_hz, 20e9, places=3)
        self.window.f_ref_spin.setValue(33.0)
        self.window._update_waveform_info()
        self.assertIn("Invalid waveform", self.window.waveform_info_label.text())

    def test_config_apply_roundtrip(self) -> None:
        config = default_config().replace(
            scatterers=(
                PointScatterer("A", (3.0, 1.0, 0.0), (2.0, 0.0, 0.0),
                               rcs_m2=4.0, kind="target"),
                PointScatterer("B", (12.0, -1.0, 0.0),
                               rcs_m2=8.0, kind="clutter"),
            ),
        )
        config = config.replace(
            receiver=config.receiver.replace(bias_uv=500000.0,
                                             noise_enabled=False),
        )
        path = self.root / "radar.json"
        save_config(path, config)
        self.window._apply_config_to_controls(config)
        restored = self.window.config_from_controls()
        self.assertEqual(restored, config)
        self.assertEqual(self.window.scene_table.rowCount(), 2)
        self.assertEqual(self.window.antennas_table.rowCount(), 2)
        self.assertFalse(self.window.bias_half_check.isChecked())

    def test_add_and_remove_parts(self) -> None:
        self.window.add_antenna("tx")
        self.assertEqual(self.window.antennas_table.rowCount(), 3)
        self.assertEqual(self.window.tx_channel_spin.maximum(), 1)
        self.window.add_scatterer("clutter")
        self.assertEqual(self.window.scene_table.rowCount(), 3)
        config = self.window.config_from_controls()
        self.assertEqual(len(config.tx_antennas), 2)
        self.assertEqual(len(config.scatterers), 3)

    def test_synthetic_capture_updates_ui(self) -> None:
        self.window.run_synthetic()
        text = self.window.detection_text.toPlainText()
        self.assertIn("range=", text)
        self.assertIn("10.", text)
        self.assertIn("resolution", self.window.acquisition_info_label.text())
        self.assertTrue(self.window.rd_heatmap._data)

    def test_server_start_and_stop(self) -> None:
        self.assertTrue(self.window.start_server())
        server = self.window._server
        self.assertIsNotNone(server)
        assert server is not None
        self.assertTrue(server.rfpll_endpoint.startswith("tcp:127.0.0.1:"))
        self.assertTrue(server.adc_endpoint.startswith("tcp:127.0.0.1:"))
        self.assertIn("tasman-rfpll.model=",
                      self.window.qemu_args_edit.toPlainText())
        self.assertIn("tasman-adc.stimulus=",
                      self.window.qemu_args_edit.toPlainText())
        self.assertFalse(self.window.start_button.isEnabled())
        self.assertTrue(self.window.stop_button.isEnabled())
        self.window.stop_server()
        self.assertIsNone(self.window._server)
        self.assertTrue(self.window.start_button.isEnabled())
        self.assertFalse(self.window.stop_button.isEnabled())


if __name__ == "__main__":
    unittest.main()
