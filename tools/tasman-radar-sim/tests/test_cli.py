# SPDX-License-Identifier: GPL-2.0-or-later
"""Subprocess tests for the headless CLI modes (no Qt required)."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

TOOL_DIR = Path(__file__).resolve().parents[1]
SCRIPT = TOOL_DIR / "tasman-radar-sim.py"


def run_cli(*arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *arguments],
        cwd=TOOL_DIR, text=True, capture_output=True, timeout=30,
    )


class CliTests(unittest.TestCase):
    def test_check_json(self) -> None:
        result = run_cli("--check", "--json")
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        self.assertAlmostEqual(payload["waveform"]["start_frequency_hz"], 24e9)
        self.assertEqual(payload["waveform"]["period_ns"], 25)
        self.assertEqual(payload["config"]["format"], "tasman-radar-sim")

    def test_simulate_json_detects_default_targets(self) -> None:
        result = run_cli("--simulate", "--json", "--chirps", "32",
                         "--samples", "64")
        self.assertEqual(result.returncode, 0, result.stderr)
        payload = json.loads(result.stdout)
        detections = payload["detections"]
        self.assertGreaterEqual(len(detections), 2)
        self.assertAlmostEqual(detections[0]["range_m"], 10.0, delta=0.5)
        self.assertAlmostEqual(detections[0]["velocity_mps"], 30.0,
                               delta=2.0)
        self.assertAlmostEqual(detections[1]["range_m"], 25.0, delta=0.5)

    def test_simulate_human_output(self) -> None:
        result = run_cli("--simulate", "--chirps", "16", "--samples", "32")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("resolution: range=", result.stdout)
        self.assertIn("det 0: range=", result.stdout)

    def test_bad_config_returns_usage_error(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "bad.json"
            path.write_text('{"format": "wrong"}')
            result = run_cli("--config", str(path), "--check")
        self.assertEqual(result.returncode, 2)
        self.assertIn("configuration format", result.stderr)

    def test_bad_simulate_arguments(self) -> None:
        result = run_cli("--simulate", "--samples", "1000")
        self.assertEqual(result.returncode, 2)
        self.assertIn("do not fit", result.stderr)

    def test_version(self) -> None:
        result = run_cli("--version")
        self.assertEqual(result.returncode, 0)
        self.assertIn("tasman-radar-sim", result.stdout)


if __name__ == "__main__":
    unittest.main()
