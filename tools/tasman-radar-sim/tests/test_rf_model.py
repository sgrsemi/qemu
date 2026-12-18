# SPDX-License-Identifier: GPL-2.0-or-later
"""Tests for RF phase integration and divider-stream prediction."""

from __future__ import annotations

import math
import sys
import unittest
from pathlib import Path

TOOL_DIR = Path(__file__).resolve().parents[1]
if str(TOOL_DIR) not in sys.path:
    sys.path.insert(0, str(TOOL_DIR))

from tasman_radar_sim.config import (  # noqa: E402
    Q25,
    RFPLLPlan,
    WaveformConfig,
    default_config,
)
from tasman_radar_sim.rf_model import (  # noqa: E402
    PlannedRF,
    RFPhaseTimeline,
    divider_q25_from_plan,
    divider_sum_q25,
    generate_plan_samples,
)


class PhaseIntegrationTests(unittest.TestCase):
    def test_constant_divider_phase(self) -> None:
        base = (600 << 25) + (Q25 // 4)
        plan = RFPLLPlan(period_ns=25, base_q25=base, step_q25=0, length=1)
        rf = PlannedRF(plan)
        self.assertAlmostEqual(rf.phase_cycles(0), 0.0, places=12)
        self.assertAlmostEqual(rf.phase_cycles(25), 0.25, places=12)
        self.assertAlmostEqual(rf.phase_cycles(50), 0.5, places=12)
        self.assertAlmostEqual(rf.phase_cycles(100), 0.0, places=12)
        self.assertAlmostEqual(rf.frequency_hz(0), 600.25 * 40e6, delta=1.0)

    def test_sawtooth_sum_matches_loop(self) -> None:
        step = 327680
        for length in (1, 7, 256):
            for count in (0, 1, 5, 20, 256, 513):
                expected = sum(
                    ((600 << 25) + (index % max(length, 1)) * step)
                    for index in range(count)
                )
                self.assertEqual(
                    divider_sum_q25(600 << 25, step, length, count),
                    expected,
                )

    def test_planned_sawtooth_wraps(self) -> None:
        plan = default_config().waveform.plan()
        self.assertEqual(divider_q25_from_plan(plan, 0), plan.base_q25)
        self.assertEqual(divider_q25_from_plan(plan, 1),
                         plan.base_q25 + plan.step_q25)
        self.assertEqual(divider_q25_from_plan(plan, 256), plan.base_q25)
        self.assertEqual(divider_q25_from_plan(plan, 257),
                         plan.base_q25 + plan.step_q25)


class TimelineTests(unittest.TestCase):
    def setUp(self) -> None:
        self.waveform = default_config().waveform
        self.plan = self.waveform.plan()
        self.start_ns = 1000

    def _ingest(self, timeline, count: int, start_index: int = 0) -> None:
        for t_ns, divider in generate_plan_samples(
            self.plan, count, start_time_ns=self.start_ns,
            start_index=start_index,
        ):
            timeline.ingest_sample(t_ns, divider)

    def test_prediction_matches_programmed_plan(self) -> None:
        timeline = RFPhaseTimeline(
            period_ns=self.waveform.period_ns, plan=self.plan,
            pll_batch_size=self.waveform.pll_batch_size,
        )
        self._ingest(timeline, 300)
        self.assertEqual(timeline.corrections, 0)
        self.assertEqual(timeline.samples, 300)
        reference = PlannedRF(self.plan, start_time_ns=self.start_ns)
        for index in (300, 301, 511, 512, 1000, 4097):
            t_ns = self.start_ns + index * 25
            self.assertEqual(
                timeline.divider_q25(t_ns, predict=True),
                int(self.plan.divider_q25(index)),
            )
            self.assertAlmostEqual(
                timeline.phase_cycles(t_ns + 7, predict=True),
                reference.phase_cycles(t_ns + 7),
                places=11,
            )

    def test_phase_is_continuous_across_received_samples(self) -> None:
        timeline = RFPhaseTimeline(
            period_ns=self.waveform.period_ns, plan=self.plan,
        )
        self._ingest(timeline, 300)
        reference = PlannedRF(self.plan, start_time_ns=self.start_ns)
        for t_ns in (self.start_ns, self.start_ns + 25 * 299 + 12,
                     self.start_ns + 25 * 300 + 13,
                     self.start_ns + 25 * 3000 + 5):
            self.assertAlmostEqual(
                timeline.phase_cycles(t_ns, predict=True),
                reference.phase_cycles(t_ns),
                places=10,
            )

    def test_auto_learning_without_plan(self) -> None:
        timeline = RFPhaseTimeline(
            period_ns=self.waveform.period_ns, plan=None,
            pll_batch_size=self.waveform.pll_batch_size,
        )
        self._ingest(timeline, 300)
        self.assertEqual(timeline.corrections, 1)  # first wrap teaches length
        for index in (300, 301, 511, 512, 1000, 4097):
            t_ns = self.start_ns + index * 25
            self.assertEqual(
                timeline.divider_q25(t_ns, predict=True),
                int(self.plan.divider_q25(index)),
            )

    def test_base_shift_is_tracked_without_losing_ramp_index(self) -> None:
        timeline = RFPhaseTimeline(
            period_ns=self.waveform.period_ns, plan=self.plan,
        )
        shifted_base = self.plan.base_q25 + 12345
        samples = []
        for index in range(200):
            t_ns = self.start_ns + index * 25
            if index < 50:
                divider = divider_q25_from_plan(self.plan, index)
            else:
                divider = shifted_base + (index % self.plan.length) * self.plan.step_q25
            samples.append((t_ns, divider))
        for t_ns, divider in samples:
            timeline.ingest_sample(t_ns, divider)
        self.assertEqual(timeline.corrections, 1)
        for index in (200, 255, 256, 300):
            t_ns = self.start_ns + index * 25
            expected = (
                shifted_base + (index % self.plan.length) * self.plan.step_q25
            )
            self.assertEqual(timeline.divider_q25(t_ns, predict=True),
                             expected)

    def test_ramp_restart_reanchors_at_base(self) -> None:
        timeline = RFPhaseTimeline(
            period_ns=self.waveform.period_ns, plan=self.plan,
        )
        samples = []
        for index in range(100):
            samples.append((self.start_ns + index * 25,
                            divider_q25_from_plan(self.plan, index)))
        for count in range(100, 300):
            index = count - 100
            samples.append((self.start_ns + count * 25,
                            divider_q25_from_plan(self.plan, index)))
        for t_ns, divider in samples:
            timeline.ingest_sample(t_ns, divider)
        self.assertEqual(timeline.corrections, 1)
        self.assertEqual(timeline.restarts, 1)
        for count in (300, 401, 500, 600):
            index = count - 100
            t_ns = self.start_ns + count * 25
            self.assertEqual(
                timeline.divider_q25(t_ns, predict=True),
                divider_q25_from_plan(self.plan, index),
            )

    def test_gap_marks_pll_inactive_and_bounds_prediction(self) -> None:
        timeline = RFPhaseTimeline(
            period_ns=self.waveform.period_ns, plan=self.plan,
            pll_batch_size=16,
        )
        self._ingest(timeline, 100)
        last_t = timeline.last_t_ns
        assert last_t is not None
        self.assertTrue(timeline.is_active_at(last_t + 10))
        self.assertTrue(timeline.is_active_at(
            last_t + timeline.holdover_ns
        ))
        self.assertFalse(timeline.is_active_at(
            last_t + timeline.holdover_ns + 1
        ))
        # Simulate PLL re-enable after a long off period.
        reenable_t = last_t + 1000 * 25
        timeline.ingest_sample(reenable_t, self.plan.base_q25)
        self.assertEqual(timeline.gaps, 1)
        self.assertIsNone(timeline.phase_cycles(
            last_t + 200 * 25, predict=True
        ))
        self.assertTrue(timeline.is_active_at(reenable_t + 25))
        self.assertIsNotNone(timeline.phase_cycles(
            reenable_t + 25, predict=True
        ))

    def test_non_monotonic_timestamp_resets_timeline(self) -> None:
        timeline = RFPhaseTimeline(
            period_ns=self.waveform.period_ns, plan=self.plan,
        )
        self._ingest(timeline, 20)
        timeline.ingest_sample(self.start_ns, self.plan.base_q25)
        self.assertEqual(timeline.samples, 1)
        self.assertEqual(timeline.last_t_ns, self.start_ns)

    def test_invalid_configuration(self) -> None:
        with self.assertRaises(ValueError):
            RFPhaseTimeline(period_ns=0)
        with self.assertRaises(ValueError):
            RFPhaseTimeline(period_ns=25, pll_batch_size=0)
        with self.assertRaises(ValueError):
            WaveformConfig(f_ref_hz=33_000_000.0)
        with self.assertRaises(ValueError):
            WaveformConfig(step_word=1 << 20)
        with self.assertRaises(ValueError):
            WaveformConfig(int_value=1 << 12)


if __name__ == "__main__":
    unittest.main()
