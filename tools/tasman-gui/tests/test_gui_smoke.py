# SPDX-License-Identifier: GPL-2.0-or-later
"""Headless smoke tests for the Qt window (skipped without Qt 6 bindings)."""

from __future__ import annotations

import os
import struct
import sys
import tempfile
import unittest
from pathlib import Path

TOOL_DIR = Path(__file__).resolve().parents[1]
if str(TOOL_DIR) not in sys.path:
    sys.path.insert(0, str(TOOL_DIR))

QT_AVAILABLE = True
try:
    from tasman_gui.main_window import MainWindow
    from tasman_gui.qtcompat import QApplication, QSettings
except ImportError:
    QT_AVAILABLE = False


def write_elf(path: Path) -> Path:
    code = struct.pack(
        "<IIIIHII",
        0x400022B7,
        0x00100313,
        0x0062A423,
        0x04000313,
        0x0305,
        0x0062A023,
        0x0000006F,
    )
    ident = b"\x7fELF\x01\x01\x01" + bytes(9)
    ehdr = struct.pack(
        "<16sHHIIIIIHHHHHH", ident, 2, 243, 1, 0x20000010,
        52, 0, 0, 52, 32, 1, 0, 0, 0,
    )
    phdr = struct.pack(
        "<IIIIIIII", 1, 0x100, 0x20000000, 0x20000000,
        16 + len(code), 16 + len(code), 5, 0x100,
    )
    path.write_bytes(
        ehdr + phdr + bytes(0x100 - len(ehdr) - len(phdr))
        + bytes(16) + code
    )
    return path


@unittest.skipUnless(QT_AVAILABLE, "PySide6/PyQt6 is not installed")
class GuiSmokeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
        try:
            cls.app = QApplication.instance() or QApplication(["tasman-gui-test"])
        except Exception as exc:  # pragma: no cover - platform plugin missing
            raise unittest.SkipTest(f"cannot create QApplication: {exc}")

    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.settings_path = self.root / "settings.ini"
        self.settings = QSettings(
            str(self.settings_path), QSettings.Format.IniFormat
        )
        self.window = MainWindow(settings=self.settings)
        self.window.hide()

    def tearDown(self) -> None:
        self.window.close()
        QApplication.processEvents()
        self.tmp.cleanup()

    def test_window_has_defaults(self) -> None:
        self.assertIn("Tasman", self.window.windowTitle())
        self.assertEqual(self.window.machine_combo.currentText(), "tasman_emu")
        self.assertEqual(self.window.adc_mode_combo.currentData(), "off")
        self.assertTrue(self.window.clear_on_start_check.isChecked())
        self.assertTrue(self.window.autoscroll_check.isChecked())

    def test_image_hint_reports_riscv_elf(self) -> None:
        elf = write_elf(self.root / "image.elf")
        self.window.kernel_edit.setText(str(elf))
        self.window._update_image_hint()
        self.assertIn("RV32", self.window.image_hint.text())

    def test_waveform_from_controls(self) -> None:
        self.window.shape_combo.setCurrentIndex(
            self.window.shape_combo.findData("sine")
        )
        self.window.frequency_spin.setValue(50_000.0)
        self.window.amplitude_spin.setValue(600.0)
        self.window.offset_spin.setValue(600.0)
        waveform = self.window._waveform_from_controls()
        self.assertEqual(waveform.shape, "sine")
        self.assertEqual(waveform.frequency_hz, 50_000.0)
        self.assertEqual(waveform.amplitude_uv, 600_000.0)
        self.assertEqual(waveform.offset_uv, 600_000.0)
        self.assertEqual(self.window.waveform_preview.waveform().shape, "sine")

    def test_collect_config_with_semihosting(self) -> None:
        elf = write_elf(self.root / "image.elf")
        self.window.qemu_edit.setText(sys.executable)
        self.window.kernel_edit.setText(str(elf))
        self.window.semihost_check.setChecked(True)
        self.window.semihost_target_combo.setCurrentText("native")
        self.window.adc_mode_combo.setCurrentIndex(
            self.window.adc_mode_combo.findData("off")
        )
        config, mode, waveform = self.window._collect_config()
        self.assertEqual(mode, "off")
        self.assertIsNone(waveform)
        command = config.build_command()
        self.assertIn("-semihosting-config", command)
        self.assertIn("enable=on,target=native", command)
        self.assertIn(str(elf), command)

    def test_collect_config_external_adc(self) -> None:
        elf = write_elf(self.root / "image.elf")
        self.window.qemu_edit.setText(sys.executable)
        self.window.kernel_edit.setText(str(elf))
        index = self.window.adc_mode_combo.findData("external")
        self.window.adc_mode_combo.setCurrentIndex(index)
        self.window.adc_endpoint_edit.setText("tcp:127.0.0.1:5555")
        config, mode, waveform = self.window._collect_config()
        self.assertEqual(mode, "external")
        self.assertIsNone(waveform)
        self.assertIn(
            "tasman-adc.stimulus=tcp:127.0.0.1:5555",
            config.build_command(),
        )

    def test_uart_append_strips_ansi_and_normalizes_crlf(self) -> None:
        self.window._append_uart("\x1b[31mred\x1b[0m\r\nplain\r\n")
        text = self.window.uart_view.toPlainText()
        self.assertIn("red", text)
        self.assertIn("plain", text)
        self.assertNotIn("\x1b", text)
        self.assertIn("red\n", text)

    def test_settings_roundtrip(self) -> None:
        elf = write_elf(self.root / "image.elf")
        self.window.qemu_edit.setText(sys.executable)
        self.window.kernel_edit.setText(str(elf))
        self.window.machine_combo.setCurrentText("tasman_emu")
        self.window.semihost_check.setChecked(True)
        self.window.adc_mode_combo.setCurrentIndex(
            self.window.adc_mode_combo.findData("internal")
        )
        self.window.frequency_spin.setValue(12_345.0)
        self.window._save_settings()
        self.settings.sync()

        second_settings = QSettings(
            str(self.settings_path), QSettings.Format.IniFormat
        )
        second = MainWindow(settings=second_settings)
        try:
            self.assertEqual(second.qemu_edit.text(), sys.executable)
            self.assertEqual(second.kernel_edit.text(), str(elf))
            self.assertTrue(second.semihost_check.isChecked())
            self.assertEqual(second.adc_mode_combo.currentData(), "internal")
            self.assertEqual(second.frequency_spin.value(), 12_345.0)
        finally:
            second.close()


if __name__ == "__main__":
    unittest.main()
