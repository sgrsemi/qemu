# SPDX-License-Identifier: GPL-2.0-or-later
"""Tests for the Qt-independent parts of the command-line entry point."""

from __future__ import annotations

import contextlib
import io
import sys
import unittest
from pathlib import Path
from unittest import mock

TOOL_DIR = Path(__file__).resolve().parents[1]
if str(TOOL_DIR) not in sys.path:
    sys.path.insert(0, str(TOOL_DIR))

from tasman_gui import app  # noqa: E402


class AppCliTests(unittest.TestCase):
    def test_help_does_not_import_qt(self) -> None:
        output = io.StringIO()
        with contextlib.redirect_stdout(output):
            with self.assertRaises(SystemExit) as raised:
                app.main(["--help"])
        self.assertEqual(raised.exception.code, 0)
        self.assertIn("Qt frontend", output.getvalue())

    def test_check_qemu_prints_detected_path(self) -> None:
        output = io.StringIO()
        with mock.patch(
            "tasman_gui.qemu.find_default_qemu",
            return_value="/opt/qemu-system-riscv32",
        ), contextlib.redirect_stdout(output):
            code = app.main(["--check-qemu"])
        self.assertEqual(code, 0)
        self.assertEqual(output.getvalue().strip(), "/opt/qemu-system-riscv32")

    def test_check_qemu_reports_missing(self) -> None:
        errors = io.StringIO()
        with mock.patch(
            "tasman_gui.qemu.find_default_qemu", return_value=None
        ), contextlib.redirect_stderr(errors):
            code = app.main(["--check-qemu"])
        self.assertEqual(code, 1)
        self.assertIn("no qemu-system-riscv32 found", errors.getvalue())

    def test_check_bundled_qemu(self) -> None:
        output = io.StringIO()
        with mock.patch(
            "tasman_gui.qemu.find_bundled_qemu",
            return_value="/tmp/_MEI/qemu/qemu-system-riscv32",
        ), contextlib.redirect_stdout(output):
            code = app.main(["--check-bundled-qemu"])
        self.assertEqual(code, 0)
        self.assertIn("qemu-system-riscv32", output.getvalue())

    def test_check_bundled_qemu_missing(self) -> None:
        errors = io.StringIO()
        with mock.patch(
            "tasman_gui.qemu.find_bundled_qemu", return_value=None
        ), contextlib.redirect_stderr(errors):
            code = app.main(["--check-bundled-qemu"])
        self.assertEqual(code, 1)
        self.assertIn("no bundled qemu-system-riscv32", errors.getvalue())


if __name__ == "__main__":
    unittest.main()
