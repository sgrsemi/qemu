# SPDX-License-Identifier: GPL-2.0-or-later
"""Smoke tests for the Linux x86_64 PyInstaller packaging script."""

from __future__ import annotations

import os
import platform
import struct
import subprocess
import sys
import tempfile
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

    @staticmethod
    def _make_qemu(directory: Path, *, valid: bool = True) -> Path:
        path = directory / "qemu-system-riscv32"
        if valid:
            path.write_bytes(
                b"\x7fELF\x02\x01\x01"
                + bytes(9)
                + struct.pack("<HH", 2, 62)  # ET_EXEC, EM_X86_64
            )
        else:
            path.write_bytes(b"not an ELF")
        path.chmod(0o755)
        return path

    def test_dry_run_with_bundled_qemu(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_qemu = self._make_qemu(Path(tmp))
            result = self.run_script(
                "--dry-run",
                "--no-venv",
                "--bundle-qemu",
                str(fake_qemu),
            )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("--add-binary", result.stdout)
        self.assertIn(f"{fake_qemu}:qemu/qemu-system-riscv32", result.stdout)

    def test_bundle_qemu_rejects_non_elf(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_qemu = self._make_qemu(Path(tmp), valid=False)
            result = self.run_script(
                "--dry-run",
                "--no-venv",
                "--bundle-qemu",
                str(fake_qemu),
            )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Linux x86_64 ELF", result.stderr)

    def test_missing_wheel_dir_fails(self) -> None:
        result = self.run_script(
            "--dry-run",
            "--no-venv",
            "--wheel-dir",
            "/no/such/wheelhouse",
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("wheel-dir directory not found", result.stderr)


if __name__ == "__main__":
    unittest.main()
