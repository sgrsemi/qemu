# SPDX-License-Identifier: GPL-2.0-or-later
"""Tests for antenna/scene geometry, radar equation and mixer/IF output."""

from __future__ import annotations

import math
import statistics
import sys
import unittest
from pathlib import Path

TOOL_DIR = Path(__file__).resolve().parents[1]
if str(TOOL_DIR) not in sys.path:
    sys.path.insert(0, str(TOOL_DIR))

from tasman_radar_sim.config import (  # noqa: E402
    AntennaElement,
    AntennaPattern,
    C_LIGHT,
    PointScatterer,
    ReceiverConfig,
    SimulationConfig,
    WaveformConfig,
)
from tasman_radar_sim.physics import (  # noqa: E402
    RadarModel,
    radar_equation_power_w,
)
from tasman_radar_sim.rf_model import PlannedRF  # noqa: E402


def _constant_config(**overrides) -> SimulationConfig:
    waveform = WaveformConfig(
        f_ref_hz=40e6, int_value=600, frac_value=0, ramp_on=False,
        step_word=0, deviation_word=0, use_plan_for_prediction=True,
    )
    receiver = ReceiverConfig(
        tx_power_dbm=10.0, chain_gain_db=70.0, system_loss_db=0.0,
        noise_enabled=False, vref_uv=1_200_000.0,
    )
    params = dict(
        waveform=waveform,
        receiver=receiver,
        tx_antennas=(AntennaElement("TX0", (0.0, 0.0, 0.0), 6.0),),
        rx_antennas=(AntennaElement("RX0", (0.0, 0.0, 0.0), 6.0),),
        scatterers=(
            PointScatterer("target", (10.0, 0.0, 0.0),
                           rcs_m2=10.0, kind="target"),
        ),
        channel_tx=0,
        channel_rx=0,
    )
    params.update(overrides)
    return SimulationConfig(**params)


class RadarEquationTests(unittest.TestCase):
    def test_standalone_equation_matches_manual_formula(self) -> None:
        power = radar_equation_power_w(
            tx_power_dbm=10.0, tx_gain_db=6.0, rx_gain_db=6.0,
            rcs_m2=10.0, tx_range_m=10.0, rx_range_m=10.0,
            frequency_hz=24e9, system_loss_db=0.0,
        )
        wavelength = C_LIGHT / 24e9
        expected = (
            0.01 * 10 ** 0.6 * 10 ** 0.6 * 10.0 * wavelength ** 2
            / ((4 * math.pi) ** 3 * 10.0 ** 4)
        )
        self.assertAlmostEqual(power, expected, delta=expected * 1e-12)

    def test_constant_lo_if_phase_and_amplitude(self) -> None:
        config = _constant_config()
        model = RadarModel(config)
        rf = PlannedRF(config.waveform.plan())
        scatterer = config.scatterers[0]
        t_ns = 200.0
        result = model.adc_voltage_uv(t_ns, rf, rf_on=True)
        self.assertTrue(result.rf_active)
        self.assertEqual(result.scatterers_used, 1)
        self.assertEqual(result.noise_uv, 0.0)

        peak = model.expected_if_peak_uv(scatterer, t_ns, rf)
        power = radar_equation_power_w(
            tx_power_dbm=10.0, tx_gain_db=6.0, rx_gain_db=6.0,
            rcs_m2=10.0, tx_range_m=10.0, rx_range_m=10.0,
            frequency_hz=24e9,
        )
        expected_peak = (
            math.sqrt(2 * power * 50.0) * 10 ** (70.0 / 20.0) * 1e6
        )
        self.assertAlmostEqual(peak, expected_peak, delta=peak * 1e-9)
        delay_s = 2 * 10.0 / C_LIGHT
        expected_if = peak * math.cos(2 * math.pi * 24e9 * delay_s)
        self.assertAlmostEqual(result.if_uv, expected_if,
                               delta=abs(expected_if) * 1e-8 + 1e-6)
        self.assertAlmostEqual(result.voltage_uv,
                               config.receiver.effective_bias_uv + expected_if,
                               delta=abs(expected_if) * 1e-8 + 1e-6)

    def test_echo_absent_before_round_trip_delay(self) -> None:
        config = _constant_config()
        model = RadarModel(config)
        rf = PlannedRF(config.waveform.plan())
        early = model.adc_voltage_uv(20.0, rf, rf_on=True)
        self.assertEqual(early.if_uv, 0.0)
        self.assertEqual(early.scatterers_used, 0)
        later = model.adc_voltage_uv(200.0, rf, rf_on=True)
        self.assertEqual(later.scatterers_used, 1)

    def test_rf_off_and_disabled_scatterers(self) -> None:
        config = _constant_config()
        model = RadarModel(config)
        rf = PlannedRF(config.waveform.plan())
        off = model.adc_voltage_uv(200.0, rf, rf_on=False)
        self.assertFalse(off.rf_active)
        self.assertEqual(off.if_uv, 0.0)
        disabled = _constant_config(scatterers=(
            PointScatterer("off", (10.0, 0.0, 0.0), rcs_m2=10.0,
                           enabled=False),
        ))
        result = RadarModel(disabled).adc_voltage_uv(
            200.0, PlannedRF(disabled.waveform.plan()), rf_on=True
        )
        self.assertEqual(result.scatterers_used, 0)
        self.assertEqual(result.if_uv, 0.0)


class GeometryAndArrayTests(unittest.TestCase):
    def test_bistatic_channel_and_channel_selection(self) -> None:
        tx0 = AntennaElement("TX0", (0.0, 0.0, 0.0), 3.0)
        tx1 = AntennaElement("TX1", (2.0, 0.0, 0.0), 4.0)
        rx0 = AntennaElement("RX0", (0.0, 1.0, 0.0), 5.0)
        target = PointScatterer("target", (10.0, 3.0, 0.0), rcs_m2=2.0)
        config = _constant_config(
            tx_antennas=(tx0, tx1), rx_antennas=(rx0,),
            scatterers=(target,), channel_tx=1, channel_rx=0,
        )
        model = RadarModel(config)
        rf = PlannedRF(config.waveform.plan())
        peak = model.expected_if_peak_uv(target, 200.0, rf)
        d_tx = math.dist(target.position_m, tx1.position_m)
        d_rx = math.dist(target.position_m, rx0.position_m)
        power = radar_equation_power_w(
            tx_power_dbm=10.0, tx_gain_db=4.0, rx_gain_db=5.0,
            rcs_m2=2.0, tx_range_m=d_tx, rx_range_m=d_rx,
            frequency_hz=24e9,
        )
        expected = math.sqrt(2 * power * 50.0) * 10 ** (70.0 / 20.0) * 1e6
        self.assertAlmostEqual(peak, expected, delta=peak * 1e-9)
        result = model.adc_voltage_uv(200.0, rf, rf_on=True)
        self.assertEqual(result.scatterers_used, 1)

        first = RadarModel(config.replace(channel_tx=0))
        first_peak = first.expected_if_peak_uv(target, 200.0, rf)
        self.assertNotAlmostEqual(peak, first_peak, delta=peak * 1e-6)

    def test_antenna_pattern_extension_changes_gain(self) -> None:
        class ExtraGain(AntennaPattern):
            def gain_db(self, direction):
                return 10.0

        plain_config = _constant_config()
        pattern_config = _constant_config(
            tx_antennas=(AntennaElement("TX0", (0.0, 0.0, 0.0), 6.0,
                                        pattern=ExtraGain()),),
        )
        rf = PlannedRF(plain_config.waveform.plan())
        plain = RadarModel(plain_config).expected_if_peak_uv(
            plain_config.scatterers[0], 200.0, rf
        )
        boosted = RadarModel(pattern_config).expected_if_peak_uv(
            pattern_config.scatterers[0], 200.0, rf
        )
        self.assertAlmostEqual(boosted / plain, math.sqrt(10.0), places=8)

    def test_antenna_phase_offset_shifts_if(self) -> None:
        base_config = _constant_config()
        shifted_config = _constant_config(
            tx_antennas=(AntennaElement("TX0", (0.0, 0.0, 0.0), 6.0,
                                        phase_deg=90.0),),
            scatterers=(
                PointScatterer("target", (10.0, 0.0, 0.0),
                               rcs_m2=10.0, phase_deg=30.0),
            ),
        )
        base = RadarModel(base_config).adc_voltage_uv(
            200.0, PlannedRF(base_config.waveform.plan()), rf_on=True
        )
        shifted = RadarModel(shifted_config).adc_voltage_uv(
            200.0, PlannedRF(shifted_config.waveform.plan()), rf_on=True
        )
        # Overall 120 degree phase offset rotates the IF vector.
        self.assertAlmostEqual(base.scatterers_used, 1)
        self.assertAlmostEqual(shifted.scatterers_used, 1)
        vector_base = complex(base.if_uv, 0.0)
        # A single real sample cannot reveal the imaginary part, so compare
        # to the cosine at the shifted angle using the known peak.
        peak = RadarModel(shifted_config).expected_if_peak_uv(
            shifted_config.scatterers[0], 200.0,
            PlannedRF(shifted_config.waveform.plan()),
        )
        delay_s = 2 * 10.0 / C_LIGHT
        angle = 2 * math.pi * 24e9 * delay_s - math.radians(120.0)
        self.assertAlmostEqual(shifted.if_uv,
                               peak * math.cos(angle),
                               delta=abs(peak) * 1e-8 + 1e-6)
        self.assertGreater(abs(vector_base), 0.0)


class NoiseTests(unittest.TestCase):
    def test_noise_sigma_formula(self) -> None:
        receiver = ReceiverConfig()
        expected = math.sqrt(
            1.380649e-23 * 290.0 * 5e6
            * 10 ** (10.0 / 10.0) * 10 ** (70.0 / 10.0) * 50.0
        ) * 1e6
        self.assertAlmostEqual(receiver.noise_sigma_uv(), expected,
                               delta=expected * 1e-12)

    def test_noise_is_deterministic_and_gaussian(self) -> None:
        config = _constant_config(
            receiver=ReceiverConfig(
                noise_enabled=True, noise_figure_db=10.0,
                noise_bandwidth_hz=5e6, chain_gain_db=70.0,
                seed=99,
            ),
            scatterers=(),
        )
        model = RadarModel(config)
        rf = PlannedRF(config.waveform.plan())
        first = model.adc_voltage_uv(1000.0, rf, rf_on=False)
        same = model.adc_voltage_uv(1000.0, rf, rf_on=False)
        self.assertEqual(first.voltage_uv, same.voltage_uv)
        self.assertNotEqual(first.noise_uv, 0.0)
        samples = [
            model.adc_voltage_uv(1000.0 + 100.0 * index, rf,
                                 rf_on=False).noise_uv
            for index in range(4000)
        ]
        sigma = model.noise_sigma_uv
        self.assertAlmostEqual(statistics.pstdev(samples), sigma,
                               delta=sigma * 0.08)
        self.assertLess(abs(statistics.fmean(samples)), sigma * 0.1)
        self.assertEqual(first.if_uv, 0.0)


if __name__ == "__main__":
    unittest.main()
