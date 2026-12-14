# SPDX-License-Identifier: GPL-2.0-or-later
"""Tests for the pure-Python FFT and synthetic range/Doppler processing."""

from __future__ import annotations

import cmath
import math
import sys
import unittest
from pathlib import Path

TOOL_DIR = Path(__file__).resolve().parents[1]
if str(TOOL_DIR) not in sys.path:
    sys.path.insert(0, str(TOOL_DIR))

from tasman_radar_sim.analysis import (  # noqa: E402
    fft,
    hann_window,
    ifft,
    next_power_of_two,
    simulate_acquisition,
)
from tasman_radar_sim.config import (  # noqa: E402
    C_LIGHT,
    PointScatterer,
    default_config,
)


class DspTests(unittest.TestCase):
    def test_fft_matches_naive_dft(self) -> None:
        values = [
            complex(index * 0.3, index * index * 0.01)
            for index in range(8)
        ]
        transformed = fft(values)
        for k in range(len(values)):
            expected = sum(
                values[n] * cmath.exp(-2j * math.pi * k * n / len(values))
                for n in range(len(values))
            )
            self.assertAlmostEqual(transformed[k], expected, places=10)

    def test_ifft_roundtrip_and_window(self) -> None:
        values = [complex(index, -index * 0.5) for index in range(16)]
        recovered = ifft(fft(values))
        for original, result in zip(values, recovered):
            self.assertAlmostEqual(original.real, result.real, places=10)
            self.assertAlmostEqual(original.imag, result.imag, places=10)
        window = hann_window(5)
        self.assertAlmostEqual(window[0], 0.0)
        self.assertAlmostEqual(window[-1], 0.0)
        self.assertAlmostEqual(max(window), 1.0)
        self.assertEqual(next_power_of_two(1), 1)
        self.assertEqual(next_power_of_two(17), 32)


class SyntheticAcquisitionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.config = default_config()
        cls.acquisition = simulate_acquisition(
            cls.config, chirps=64, samples_per_chirp=64,
            sample_rate_hz=10e6,
        )

    def test_target_and_clutter_are_detected(self) -> None:
        detections = self.acquisition.detections
        self.assertGreaterEqual(len(detections), 2)
        car = detections[0]
        self.assertAlmostEqual(car.range_m, 10.0, delta=0.5)
        self.assertAlmostEqual(car.velocity_mps, 30.0, delta=2.0)
        wall = detections[1]
        self.assertAlmostEqual(wall.range_m, 25.0, delta=0.5)
        self.assertAlmostEqual(wall.velocity_mps, 0.0, delta=1.0)
        self.assertGreater(car.level_db - wall.level_db, 1.0)

    def test_resolution_and_unambiguous_limits(self) -> None:
        waveform = self.config.waveform
        expected_range_res = C_LIGHT / (2 * waveform.sweep_bandwidth_hz)
        self.assertAlmostEqual(self.acquisition.range_resolution_m,
                               expected_range_res, places=6)
        doppler_res = 1.0 / (64 * waveform.chirp_duration_s)
        wavelength = C_LIGHT / (0.5 * (waveform.start_frequency_hz
                                       + waveform.stop_frequency_hz))
        self.assertAlmostEqual(self.acquisition.velocity_resolution_mps,
                               doppler_res * wavelength / 2, places=6)
        self.assertAlmostEqual(
            self.acquisition.max_range_m,
            C_LIGHT * (10e6 / 2) / (2 * waveform.slope_hz_per_s),
            places=3,
        )

    def test_acquisition_is_deterministic(self) -> None:
        second = simulate_acquisition(
            self.config, chirps=64, samples_per_chirp=64,
            sample_rate_hz=10e6,
        )
        self.assertEqual(self.acquisition.samples_uv, second.samples_uv)
        self.assertEqual(self.acquisition.map_db, second.map_db)

    def test_unquantized_and_longer_capture(self) -> None:
        acquisition = simulate_acquisition(
            self.config, chirps=32, samples_per_chirp=128,
            sample_rate_hz=20e6, quantize=False,
        )
        self.assertFalse(acquisition.quantized)
        self.assertEqual(len(acquisition.samples_uv), 32)
        self.assertEqual(len(acquisition.samples_uv[0]), 128)
        self.assertTrue(acquisition.detections)

    def test_multiple_targets_are_resolved(self) -> None:
        config = self.config.replace(scatterers=(
            PointScatterer("near", (5.0, 0.0, 0.0), (0.0, 0.0, 0.0),
                           rcs_m2=20.0),
            PointScatterer("far", (20.0, 0.0, 0.0), (0.0, 0.0, 0.0),
                           rcs_m2=200.0),
        ))
        acquisition = simulate_acquisition(
            config, chirps=32, samples_per_chirp=64,
            sample_rate_hz=10e6,
        )
        ranges = sorted(det.range_m for det in acquisition.detections[:2])
        self.assertAlmostEqual(ranges[0], 5.0, delta=0.5)
        self.assertAlmostEqual(ranges[1], 20.0, delta=0.5)

    def test_invalid_acquisition_arguments(self) -> None:
        stationary = self.config.replace(
            waveform=self.config.waveform.replace(ramp_on=False)
        )
        with self.assertRaises(ValueError):
            simulate_acquisition(stationary, chirps=8, samples_per_chirp=16)
        with self.assertRaises(ValueError):
            simulate_acquisition(self.config, chirps=8,
                                 samples_per_chirp=1000)
        with self.assertRaises(ValueError):
            simulate_acquisition(self.config, chirps=8,
                                 samples_per_chirp=16,
                                 sample_rate_hz=3_333_333.0)
        with self.assertRaises(ValueError):
            simulate_acquisition(self.config, chirps=1,
                                 samples_per_chirp=16)


if __name__ == "__main__":
    unittest.main()
