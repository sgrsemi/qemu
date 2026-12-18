# SPDX-License-Identifier: GPL-2.0-or-later
"""Configuration validation, derivation and JSON serialisation tests."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

TOOL_DIR = Path(__file__).resolve().parents[1]
if str(TOOL_DIR) not in sys.path:
    sys.path.insert(0, str(TOOL_DIR))

from tasman_radar_sim.config import (  # noqa: E402
    AntennaElement,
    ConfigError,
    PointScatterer,
    ReceiverConfig,
    SimulationConfig,
    WaveformConfig,
    config_from_dict,
    default_config,
    load_config,
    save_config,
)


class WaveformDerivationTests(unittest.TestCase):
    def test_default_is_the_documented_example(self) -> None:
        waveform = default_config().waveform
        self.assertEqual(waveform.period_ns, 25)
        self.assertEqual(waveform.pattern_length, 256)
        self.assertAlmostEqual(waveform.start_frequency_hz, 24e9)
        self.assertAlmostEqual(waveform.stop_frequency_hz,
                               24e9 + 255 * 390625)
        self.assertAlmostEqual(waveform.span_hz, 99_609_375.0)
        self.assertEqual(waveform.chirp_duration_ns, 6400)
        self.assertAlmostEqual(waveform.slope_hz_per_s, 15.625e12,
                               delta=1.0)
        self.assertAlmostEqual(waveform.sweep_bandwidth_hz, 1e8)
        self.assertEqual(waveform.rf_holdover_ns, (256 + 2) * 25)

    def test_step_word_zero_disables_ramp_even_if_ramp_on(self) -> None:
        waveform = WaveformConfig(ramp_on=True, step_word=0,
                                  deviation_word=12345)
        self.assertEqual(waveform.step_q25, 0)
        self.assertEqual(waveform.pattern_length, 1)
        self.assertFalse(waveform.ramp_active)
        self.assertEqual(waveform.slope_hz_per_s, 0.0)

    def test_negative_deviation_gives_falling_ramp(self) -> None:
        waveform = WaveformConfig(ramp_on=True, step_word=10,
                                  deviation_word=-1000)
        self.assertLess(waveform.frequency_step_hz, 0)
        self.assertLess(waveform.slope_hz_per_s, 0)
        self.assertEqual(waveform.pattern_length, 10)

    def test_waveform_validation(self) -> None:
        cases = [
            {"f_ref_hz": 33_000_000.0},
            {"f_ref_hz": 0.0},
            {"int_value": 4096},
            {"frac_value": -1},
            {"frac_value": 1 << 25},
            {"step_word": 1 << 20},
            {"deviation_word": 1 << 31},
            {"pll_batch_size": 0},
            {"pll_batch_size": 1025},
            {"ramp_on": 1},
        ]
        for kwargs in cases:
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ConfigError):
                    WaveformConfig(**kwargs)

    def test_receiver_validation(self) -> None:
        self.assertAlmostEqual(ReceiverConfig().effective_bias_uv, 600_000.0)
        self.assertEqual(ReceiverConfig(bias_uv=500_000.0).effective_bias_uv,
                         500_000.0)
        for kwargs in (
            {"noise_bandwidth_hz": 0.0},
            {"vref_uv": 0.0},
            {"impedance_ohm": 0.0},
            {"system_loss_db": -1.0},
            {"noise_figure_db": -1.0},
            {"seed": -1},
            {"noise_temperature_k": 0.0},
        ):
            with self.subTest(kwargs=kwargs):
                with self.assertRaises(ConfigError):
                    ReceiverConfig(**kwargs)


class SerialisationTests(unittest.TestCase):
    def test_roundtrip(self) -> None:
        config = default_config()
        self.assertEqual(config_from_dict(config.to_dict()), config)
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "radar.json"
            save_config(path, config)
            self.assertEqual(load_config(path), config)
            raw = json.loads(path.read_text())
            self.assertEqual(raw["format"], "tasman-radar-sim")
            self.assertEqual(raw["version"], 1)

    def test_partial_document_uses_section_defaults(self) -> None:
        config = config_from_dict({"format": "tasman-radar-sim",
                                   "version": 1})
        self.assertEqual(config, default_config())

    def test_unknown_fields_and_bad_versions_rejected(self) -> None:
        data = default_config().to_dict()
        with self.assertRaises(ConfigError):
            config_from_dict({**data, "typo": 1})
        with self.assertRaises(ConfigError):
            config_from_dict({**data, "version": 2})
        with self.assertRaises(ConfigError):
            config_from_dict({**data, "format": "other"})
        bad = json.loads(json.dumps(data))
        bad["waveform"]["unknown"] = 1
        with self.assertRaises(ConfigError):
            config_from_dict(bad)
        bad = json.loads(json.dumps(data))
        bad["antennas"]["tx"] = []
        with self.assertRaises(ConfigError):
            config_from_dict(bad)
        bad = json.loads(json.dumps(data))
        bad["channel"] = {"tx": 5, "rx": 0}
        with self.assertRaises(ConfigError):
            config_from_dict(bad)
        bad = json.loads(json.dumps(data))
        bad["scatterers"][0]["kind"] = "unknown"
        with self.assertRaises(ConfigError):
            config_from_dict(bad)
        bad = json.loads(json.dumps(data))
        bad["scatterers"][0]["rcs_m2"] = -1
        with self.assertRaises(ConfigError):
            config_from_dict(bad)

    def test_load_missing_or_invalid_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            missing = Path(directory) / "missing.json"
            with self.assertRaises(ConfigError):
                load_config(missing)
            invalid = Path(directory) / "invalid.json"
            invalid.write_text("{not json")
            with self.assertRaises(ConfigError):
                load_config(invalid)

    def test_examples_load(self) -> None:
        examples = TOOL_DIR / "examples"
        for path in sorted(examples.glob("*.json")):
            with self.subTest(path=path.name):
                config = load_config(path)
                self.assertIsInstance(config, SimulationConfig)
        array_config = load_config(examples / "array_2tx1rx_24ghz.json")
        self.assertEqual(len(array_config.tx_antennas), 2)
        self.assertEqual(array_config.channel_tx, 1)
        self.assertEqual(array_config.tx.name, "TX1")
        self.assertIsInstance(array_config.tx, AntennaElement)
        self.assertIsInstance(array_config.scatterers[0], PointScatterer)


if __name__ == "__main__":
    unittest.main()
