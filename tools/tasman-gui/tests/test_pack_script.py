# SPDX-License-Identifier: GPL-2.0-or-later
"""Smoke tests for the Linux x86_64 PyInstaller packaging script."""

from __future__ import annotations

import platform
import subprocess
import sys
import unittest
from pathlib import Path

TOOL_DIR = Path(__file__).resolve().parents[1]
SCRIPT = TOOL_DIR / "pack-linux-x64.sh"

PACKAGING_SUPPORTED = (
    sys.platform.startswith("linux")
    and platform.machine().lower() in ("x86_64", "amd64")
)


@unittest.skipUnless(
    PACKAGING_SUPPORTED, "packaging script only supports Linux x86_64"
)
class PackScriptTests(unittest.TestCase):
    def run_script(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [str(SCRIPT), *args],
            capture_output=True,
            text=True,
            timeout=30,
            cwd=str(TOOL_DIR),
        )

    def test_help(self) -> None:
        result = self.run_script("--help")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Build the Tasman GUI", result.stdout)
        self.assertIn("Only Linux x86_64", result.stdout)

    def test_dry_run_onefile(self) -> None:
        result = self.run_script("--dry-run", "--no-venv")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("-m PyInstaller", result.stdout)
        self.assertIn("--onefile", result.stdout)
        self.assertIn("--collect-submodules tasman_gui", result.stdout)
        self.assertIn("tasman-gui.py", result.stdout)

    def test_dry_run_onedir(self) -> None:
        result = self.run_script("--dry-run", "--no-venv", "--onedir")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--onedir", result.stdout)
        self.assertNotIn("--onefile", result.stdout)


if __name__ == "__main__":
    unittest.main()
