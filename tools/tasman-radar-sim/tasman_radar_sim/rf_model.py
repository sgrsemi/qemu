# SPDX-License-Identifier: GPL-2.0-or-later
"""RFPLL divider stream -> phase-continuous RF local oscillator.

QEMU emits one fractional divider sample per reference cycle::

    f_out = divider_q25 / 2**25 * f_ref

The VCO phase is the time integral of that frequency.  In units of cycles,
one complete reference interval contributes ``divider_q25 / 2**25`` cycles,
so the integration does not even need the absolute reference frequency.

Two RF sources are provided:

* :class:`RFPhaseTimeline` follows a *received* divider stream.  Samples are
  checked against the programmed sawtooth (or against a pattern learned from
  the stream), and the latest segment can be extrapolated over the ADC
  prefetch interval.  This is where the external model corrects its
  prediction whenever new, authoritative dividers arrive from QEMU.
* :class:`PlannedRF` evaluates the programmed waveform analytically.  It is
  used for offline synthetic acquisitions and detector validation.

The analog PLL loop (charge pump, loop filter, VCO pulling and phase noise)
is intentionally outside this module: the RFPLL device under test already
defines the divider-versus-time stimulus, and this module turns it into a
proper RF phase/frequency at the VCO.  A more detailed analog loop can be
inserted by replacing this RF source with another object implementing
``phase_cycles()``, ``frequency_hz()`` and ``is_active_at()``.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Iterable, Iterator

from .config import Q25, RFPLLPlan, WaveformConfig

#: A divider sample: (QEMU virtual timestamp in ns, divider in units of 2^-25).
DividerSample = tuple[int, int]


def divider_sum_q25(base_q25: int, step_q25: int, length: int, count: int) -> int:
    """Sum of ``count`` consecutive divider values of a sawtooth pattern.

    Pattern value at index ``n`` is ``base + (n mod length) * step``.  The
    sum is exact integer arithmetic; this avoids accumulated floating-point
    phase error even for multi-million-sample traces.
    """

    if count <= 0:
        return 0
    if step_q25 == 0 or length <= 1:
        return count * base_q25
    repeats, remainder = divmod(count, length)
    one_period = (
        length * base_q25
        + step_q25 * length * (length - 1) // 2
    )
    return (
        repeats * one_period
        + remainder * base_q25
        + step_q25 * remainder * (remainder - 1) // 2
    )


def divider_q25_from_plan(plan: RFPLLPlan, index: int) -> int:
    """Integer divider for an integer reference-sample index."""

    if plan.step_q25 == 0 or plan.length <= 1:
        return plan.base_q25
    return plan.base_q25 + (index % plan.length) * plan.step_q25


def generate_plan_samples(plan: RFPLLPlan, count: int,
                          start_time_ns: int = 0,
                          start_index: int = 0) -> Iterator[DividerSample]:
    """Yield ``count`` ideal divider samples for a programmed plan."""

    for offset in range(count):
        yield (
            start_time_ns + (start_index + offset) * plan.period_ns,
            divider_q25_from_plan(plan, start_index + offset),
        )


@dataclass
class RFSegment:
    """One uninterrupted run of a repeating divider pattern."""

    start_time_ns: int
    period_ns: int
    base_q25: int
    step_q25: int | None
    length: int | None
    phase0_cycles: float
    observed: int = 1

    def value_q25_at(self, index: int) -> int:
        step = self.step_q25
        if step is None or step == 0:
            return self.base_q25
        if self.length is None or self.length <= 1:
            return self.base_q25 + index * step
        return self.base_q25 + (index % self.length) * step

    def sum_q25(self, count: int) -> int:
        if count <= 0:
            return 0
        step = self.step_q25 or 0
        if step == 0:
            return count * self.base_q25
        if self.length is None or self.length <= 1:
            return count * self.base_q25 + step * count * (count - 1) // 2
        return divide_sum(self.base_q25, step, self.length, count)

    def phase_at(self, t_ns: float, *, predict: bool = True) -> float | None:
        elapsed = t_ns - self.start_time_ns
        if elapsed < 0:
            return None
        if not predict and elapsed > self.observed * self.period_ns:
            return None
        index = int(elapsed // self.period_ns)
        remainder = elapsed - index * self.period_ns
        whole = self.sum_q25(index)
        partial = self.value_q25_at(index) * (remainder / self.period_ns)
        phase = (
            self.phase0_cycles
            + (whole % Q25) / Q25
            + partial / Q25
        )
        return phase % 1.0

    def frequency_hz(self, t_ns: float, *, predict: bool = True) -> float | None:
        elapsed = t_ns - self.start_time_ns
        if elapsed < 0:
            return None
        if not predict and elapsed > self.observed * self.period_ns:
            return None
        index = int(elapsed // self.period_ns)
        value = self.value_q25_at(index)
        return value * (1e9 / self.period_ns) / Q25


def divide_sum(base_q25: int, step_q25: int, length: int, count: int) -> int:
    return divider_sum_q25(base_q25, step_q25, length, count)


class RFPhaseTimeline:
    """Track the divider stream and integrate it into LO phase.

    The class is not internally locked.  The socket server owns a lock so
    that an RFPLL batch and an ADC request see one consistent RF timeline.
    """

    def __init__(self, *, period_ns: int | None = None,
                 plan: RFPLLPlan | None = None,
                 pll_batch_size: int = 256) -> None:
        if period_ns is None and plan is not None:
            period_ns = plan.period_ns
        if period_ns is None:
            raise ValueError("period_ns or plan is required")
        if period_ns <= 0:
            raise ValueError("period_ns must be positive")
        if not 1 <= pll_batch_size <= 1024:
            raise ValueError("pll_batch_size must be 1..1024")
        self._initial_period_ns = int(period_ns)
        self._plan = plan
        self._pll_batch_size = int(pll_batch_size)
        self.reset()

    # -- lifecycle ------------------------------------------------------
    def reset(self) -> None:
        self.segments: list[RFSegment] = []
        self.period_ns = self._initial_period_ns
        self.first_t_ns: int | None = None
        self.last_t_ns: int | None = None
        self.last_divider_q25: int | None = None
        self.samples = 0
        self.corrections = 0
        self.gaps = 0
        self.restarts = 0
        self.last_correction_q25 = 0
        self.last_correction_time_ns: int | None = None

    @property
    def plan(self) -> RFPLLPlan | None:
        return self._plan

    @property
    def f_ref_hz(self) -> float:
        return 1e9 / self.period_ns

    @property
    def holdover_ns(self) -> int:
        """Maximum age of the newest divider while the PLL is streaming."""

        return max(4 * self.period_ns,
                   (self._pll_batch_size + 2) * self.period_ns)

    @property
    def last_frequency_hz(self) -> float | None:
        if self.last_divider_q25 is None:
            return None
        return self.last_divider_q25 * self.f_ref_hz / Q25

    # -- ingest ---------------------------------------------------------
    def ingest_batch(self, samples: Iterable[DividerSample]) -> int:
        corrections = 0
        for t_ns, divider_q25 in samples:
            if self.ingest_sample(t_ns, divider_q25):
                corrections += 1
        return corrections

    def _plan_pattern(self, divider_q25: int) -> tuple[int | None, int | None]:
        plan = self._plan
        if plan is not None and divider_q25 == plan.base_q25:
            return plan.step_q25, plan.length
        return None, None

    def _append_segment(self, t_ns: int, divider_q25: int, phase0: float,
                        step_q25: int | None, length: int | None,
                        observed: int = 1) -> RFSegment:
        segment = RFSegment(
            start_time_ns=int(t_ns),
            period_ns=self.period_ns,
            base_q25=int(divider_q25),
            step_q25=step_q25,
            length=length,
            phase0_cycles=phase0,
            observed=observed,
        )
        self.segments.append(segment)
        return segment

    def ingest_sample(self, t_ns: int, divider_q25: int) -> bool:
        """Consume one authoritative divider sample.

        Returns ``True`` when the sample disagreed with the expected pattern
        and the predictor had to be corrected (base shift, restart, wrap
        learning, or ramp enable/disable).  With a correct register plan an
        undisturbed stream returns ``False`` for every sample.
        """

        t_ns = int(t_ns)
        divider_q25 = int(divider_q25)

        if self.last_t_ns is not None and t_ns <= self.last_t_ns:
            # QEMU time is monotonic within a session.  A backwards step is a
            # new session (e.g. machine reset without a fresh connection).
            self.reset()

        if self.first_t_ns is None:
            step, length = self._plan_pattern(divider_q25)
            self._append_segment(t_ns, divider_q25, 0.0, step, length)
            self.first_t_ns = self.last_t_ns = t_ns
            self.last_divider_q25 = divider_q25
            self.samples = 1
            return False

        assert self.last_t_ns is not None
        delta = t_ns - self.last_t_ns
        if delta <= 0:
            # Same timestamp (should not happen in a valid stream): keep the
            # previous value and ignore the duplicate for integration.
            return False

        if delta != self.period_ns:
            # PLL was disabled and re-enabled, or the stream skipped several
            # reference cycles.  RF phase is re-anchored and the new segment
            # starts at the first sample (normally the base divider).
            step, length = self._plan_pattern(divider_q25)
            self.gaps += 1
            self._append_segment(t_ns, divider_q25, 0.0, step, length)
            self.last_t_ns = t_ns
            self.last_divider_q25 = divider_q25
            self.samples += 1
            return True

        segment = self.segments[-1]
        index = segment.observed
        corrected = self._ingest_contiguous(t_ns, divider_q25, index, segment)
        self.last_t_ns = t_ns
        self.last_divider_q25 = divider_q25
        self.samples += 1
        return corrected

    def _ingest_contiguous(self, t_ns: int, divider_q25: int, index: int,
                           segment: RFSegment) -> bool:
        if segment.step_q25 is None:
            if index != 1:
                # A segment always learns its step from its second sample.
                phase0 = self._phase_at_locked(t_ns, predict=True) or 0.0
                self._append_segment(t_ns, divider_q25, phase0,
                                     None, None, observed=1)
                self.corrections += 1
                self.last_correction_q25 = divider_q25
                self.last_correction_time_ns = t_ns
                return True
            segment.step_q25 = divider_q25 - segment.base_q25
            if segment.step_q25 == 0:
                segment.length = 1
            segment.observed += 1
            return False

        expected = segment.value_q25_at(index)
        if divider_q25 == expected:
            segment.observed += 1
            return False

        self.corrections += 1
        self.last_correction_q25 = divider_q25 - expected
        self.last_correction_time_ns = t_ns

        if segment.step_q25 != 0:
            if segment.length is None:
                if divider_q25 == segment.base_q25 and index > 0:
                    # First wrap of an auto-learned sawtooth.
                    segment.length = index
                    segment.observed += 1
                    return True
                # Base (INT/FRAC) changed while the ramp index continues.
                segment.base_q25 = divider_q25 - index * segment.step_q25
                segment.observed += 1
                return True
            if divider_q25 == segment.base_q25 and index % segment.length != 0:
                # Ramp restarted at its base.  Keep the known step/length and
                # start a fresh segment with continuous VCO phase.
                phase0 = self._phase_at_locked(t_ns, predict=True)
                self._append_segment(
                    t_ns, divider_q25, phase0 if phase0 is not None else 0.0,
                    segment.step_q25, segment.length, observed=1,
                )
                self.restarts += 1
                return True
            # Base shift: adjust the base so the current sample matches while
            # preserving the ramp index, length and phase continuity.
            offset = index % segment.length
            segment.base_q25 = divider_q25 - offset * segment.step_q25
            segment.observed += 1
            return True

        # Constant segment that suddenly changes (ramp enabled): re-anchor at
        # the previous sample so index 0 is the base and index 1 is the new
        # value.
        if divider_q25 == segment.base_q25:
            segment.observed += 1
            return True
        previous_t = t_ns - self.period_ns
        previous_value = segment.base_q25
        phase_previous = self._phase_at_locked(previous_t, predict=True)
        if segment.observed > 1:
            segment.observed -= 1
        else:
            self.segments.pop()
        self._append_segment(
            previous_t,
            previous_value,
            phase_previous if phase_previous is not None else 0.0,
            divider_q25 - previous_value,
            None,
            observed=2,
        )
        return True

    # -- queries --------------------------------------------------------
    def _find_segment_index(self, t_ns: float) -> int | None:
        for index in range(len(self.segments) - 1, -1, -1):
            if t_ns >= self.segments[index].start_time_ns:
                return index
        return None

    def _locate(self, t_ns: float, predict: bool
                ) -> tuple[RFSegment, int] | None:
        index = self._find_segment_index(t_ns)
        if index is None:
            return None
        segment = self.segments[index]
        elapsed = t_ns - segment.start_time_ns
        if elapsed < 0:
            return None
        actual_end = segment.observed * segment.period_ns
        if elapsed > actual_end:
            if not predict:
                return None
            if index + 1 < len(self.segments):
                # The next segment is already known; a query in the gap
                # means the PLL was disabled between the two segments.
                if t_ns < self.segments[index + 1].start_time_ns:
                    return None
        k = int(elapsed // segment.period_ns)
        return segment, k

    def _phase_at_locked(self, t_ns: float, *, predict: bool) -> float | None:
        located = self._locate(t_ns, predict)
        if located is None:
            return None
        segment, _ = located
        return segment.phase_at(t_ns, predict=True)

    def phase_cycles(self, t_ns: float, *, predict: bool = False) -> float | None:
        """LO phase in cycles (modulo 1) at a QEMU virtual time.

        ``predict=True`` extends the current pattern beyond the newest
        received divider.  A query in a known PLL-off gap still returns
        ``None`` even with prediction enabled.
        """

        return self._phase_at_locked(t_ns, predict=predict)

    def divider_q25(self, t_ns: float, *,
                    predict: bool = False) -> int | None:
        located = self._locate(t_ns, predict)
        if located is None:
            return None
        segment, k = located
        return segment.value_q25_at(k)

    def frequency_hz(self, t_ns: float, *,
                     predict: bool = False) -> float | None:
        divider = self.divider_q25(t_ns, predict=predict)
        if divider is None:
            return None
        return divider * self.f_ref_hz / Q25

    def is_active_at(self, now_ns: int) -> bool:
        """Whether the PLL should be considered running at ``now_ns``.

        Normal streaming can leave the newest received divider up to
        ``pll_batch_size`` reference cycles behind QEMU's virtual clock.  If
        QEMU has advanced beyond that allowance without sending a sample, the
        PLL was disabled and the LO is treated as absent.
        """

        if self.last_t_ns is None or not self.segments:
            return False
        if now_ns < self.segments[0].start_time_ns:
            return False
        index = self._find_segment_index(now_ns)
        if index is None:
            return False
        segment = self.segments[index]
        actual_end = segment.start_time_ns + segment.observed * segment.period_ns
        if now_ns <= actual_end:
            return True
        if index + 1 < len(self.segments):
            # There is a known later segment, so this is a PLL-off gap.
            return False
        return now_ns - self.last_t_ns <= self.holdover_ns

    def snapshot(self) -> dict[str, object]:
        return {
            "samples": self.samples,
            "segments": len(self.segments),
            "corrections": self.corrections,
            "gaps": self.gaps,
            "restarts": self.restarts,
            "period_ns": self.period_ns,
            "last_t_ns": self.last_t_ns,
            "last_divider_q25": self.last_divider_q25,
            "last_frequency_hz": self.last_frequency_hz,
            "first_t_ns": self.first_t_ns,
            "last_correction_q25": self.last_correction_q25,
            "last_correction_time_ns": self.last_correction_time_ns,
            "holdover_ns": self.holdover_ns,
        }


class PlannedRF:
    """Analytic RF source for a programmed :class:`RFPLLPlan`.

    This is used when no live QEMU stream exists (synthetic acquisitions and
    tests).  It behaves like an RF source that has been running since
    ``start_time_ns``.
    """

    def __init__(self, plan: RFPLLPlan, *,
                 start_time_ns: int = 0, active: bool = True) -> None:
        self.plan = plan
        self.start_time_ns = int(start_time_ns)
        self.active = bool(active)

    @property
    def period_ns(self) -> int:
        return self.plan.period_ns

    @property
    def f_ref_hz(self) -> float:
        return self.plan.f_ref_hz

    def _index(self, t_ns: float) -> int | None:
        if not self.active or t_ns < self.start_time_ns:
            return None
        elapsed = t_ns - self.start_time_ns
        return int(elapsed // self.plan.period_ns)

    def phase_cycles(self, t_ns: float, *, predict: bool = True) -> float | None:
        index = self._index(t_ns)
        if index is None:
            return None
        elapsed = t_ns - self.start_time_ns
        remainder = elapsed - index * self.plan.period_ns
        whole = divider_sum_q25(
            self.plan.base_q25, self.plan.step_q25,
            self.plan.length, index,
        )
        partial = self.plan.divider_q25(index) * (remainder / self.plan.period_ns)
        phase = (whole % Q25) / Q25 + partial / Q25
        return phase % 1.0

    def frequency_hz(self, t_ns: float, *, predict: bool = True) -> float | None:
        index = self._index(t_ns)
        if index is None:
            return None
        return self.plan.frequency_hz(index)

    def divider_q25(self, t_ns: float, *, predict: bool = True) -> int | None:
        index = self._index(t_ns)
        if index is None:
            return None
        return int(round(self.plan.divider_q25(index)))

    def is_active_at(self, now_ns: int) -> bool:
        return self.active and now_ns >= self.start_time_ns

    @property
    def last_t_ns(self) -> int | None:
        return None


def planned_rf_for_config(config: WaveformConfig, *,
                          start_time_ns: int = 0) -> PlannedRF:
    """Convenience wrapper around the register plan of a waveform."""

    return PlannedRF(config.plan(), start_time_ns=start_time_ns)


def phase_cycles_from_plan(plan: RFPLLPlan, elapsed_ns: float) -> float | None:
    """Phase in cycles for an ideal PLL enabled at time zero."""

    if elapsed_ns < 0:
        return None
    return PlannedRF(plan).phase_cycles(elapsed_ns)


__all__ = [
    "DividerSample",
    "PlannedRF",
    "RFPhaseTimeline",
    "RFSegment",
    "divider_q25_from_plan",
    "divider_sum_q25",
    "generate_plan_samples",
    "phase_cycles_from_plan",
    "planned_rf_for_config",
]
