# SPDX-License-Identifier: GPL-2.0-or-later
"""Pure-Python FMCW range/Doppler analysis and offline acquisition.

The simulator itself is independent of this module: QEMU's guest firmware
performs the FFTs on the samples delivered through the ADC socket.  This
module is used by the GUI's *synthetic capture* view, by the headless
``--simulate`` mode and by the tests to validate that the physical IF model
actually produces detectable range/Doppler peaks.

A real-valued ADC stream is analysed the same way a real FMCW receiver can
be: fast-time FFT for range bins, then slow-time FFT across chirps for the
Doppler of each range bin.  The positive-frequency range bins retain the
phase evolution needed to resolve Doppler sign.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Sequence

from .config import C_LIGHT, SimulationConfig
from .physics import RadarModel
from .rf_model import PlannedRF

_TINY = 1e-30


# ---------------------------------------------------------------------------
# Small DSP toolbox
# ---------------------------------------------------------------------------


def next_power_of_two(value: int) -> int:
    if value <= 1:
        return 1
    return 1 << (value - 1).bit_length()


def fft(values: Sequence[complex]) -> list[complex]:
    """Iterative radix-2 Cooley-Tukey FFT (length must be a power of two)."""

    data = [complex(value) for value in values]
    n = len(data)
    if n == 0:
        return []
    if n & (n - 1):
        raise ValueError("FFT length must be a power of two")
    j = 0
    for i in range(1, n):
        bit = n >> 1
        while j & bit:
            j ^= bit
            bit >>= 1
        j ^= bit
        if i < j:
            data[i], data[j] = data[j], data[i]
    length = 2
    while length <= n:
        angle = -2.0 * math.pi / length
        w_length = complex(math.cos(angle), math.sin(angle))
        half = length >> 1
        for start in range(0, n, length):
            w = 1.0 + 0.0j
            for offset in range(half):
                u = data[start + offset]
                v = data[start + offset + half] * w
                data[start + offset] = u + v
                data[start + offset + half] = u - v
                w *= w_length
        length <<= 1
    return data


def ifft(values: Sequence[complex]) -> list[complex]:
    n = len(values)
    if n == 0:
        return []
    transformed = fft([value.conjugate() for value in values])
    return [value.conjugate() / n for value in transformed]


def hann_window(n: int) -> list[float]:
    if n <= 1:
        return [1.0] * max(n, 0)
    denominator = n - 1
    return [
        0.5 - 0.5 * math.cos(2.0 * math.pi * index / denominator)
        for index in range(n)
    ]


def _pad(values: Sequence[complex], size: int) -> list[complex]:
    if size < len(values):
        raise ValueError("zero-padding target is shorter than the input")
    return list(values) + [0j] * (size - len(values))


# ---------------------------------------------------------------------------
# Synthetic acquisition and range/Doppler processing
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Detection:
    range_m: float
    velocity_mps: float
    level_db: float
    range_bin: int
    doppler_bin: int


@dataclass
class Acquisition:
    samples_uv: list[list[float]]
    chirps: int
    samples_per_chirp: int
    sample_rate_hz: float
    sample_period_ns: int
    chirp_duration_ns: int
    range_m: list[float]
    velocity_mps: list[float]
    map_db: list[list[float]]
    detections: list[Detection]
    range_resolution_m: float
    velocity_resolution_mps: float
    max_range_m: float
    max_velocity_mps: float
    quantized: bool

    def strongest(self, count: int = 5) -> list[Detection]:
        return self.detections[:count]

    def summary(self) -> str:
        lines = [
            f"chirps={self.chirps} samples/chirp={self.samples_per_chirp} "
            f"rate={self.sample_rate_hz / 1e6:.6f} MHz",
            f"resolution: range={self.range_resolution_m:.3f} m, "
            f"velocity={self.velocity_resolution_mps:.3f} m/s",
            f"unambiguous: range<={self.max_range_m:.2f} m, "
            f"|velocity|<={self.max_velocity_mps:.2f} m/s",
        ]
        if not self.detections:
            lines.append("no detections above the display threshold")
        for index, detection in enumerate(self.detections):
            lines.append(
                f"det {index}: range={detection.range_m:.3f} m, "
                f"velocity={detection.velocity_mps:.3f} m/s, "
                f"level={detection.level_db:.2f} dB"
            )
        return "\n".join(lines)


def _quantize_12bit(voltage_uv: float, vref_uv: float) -> float:
    if voltage_uv <= 0.0:
        code = 0
    elif voltage_uv >= vref_uv:
        code = 4095
    else:
        code = int(voltage_uv * 4096.0 / vref_uv)
    return (code - 2048) * vref_uv / 4096.0


def simulate_acquisition(
    config: SimulationConfig,
    *,
    chirps: int = 64,
    samples_per_chirp: int = 64,
    sample_rate_hz: float = 10_000_000.0,
    quantize: bool = True,
    warmup_chirps: int | None = None,
    range_fft_size: int | None = None,
    doppler_fft_size: int | None = None,
    max_detections: int = 8,
    detection_threshold_db: float = -25.0,
) -> Acquisition:
    """Generate a synthetic FMCW acquisition and extract range/Doppler peaks.

    This bypasses the socket protocols and evaluates the same
    :class:`~tasman_radar_sim.physics.RadarModel` against an analytic
    :class:`~tasman_radar_sim.rf_model.PlannedRF` source.  It is useful for
    validating a scene and for the GUI preview.
    """

    if not isinstance(chirps, int) or chirps < 2:
        raise ValueError("chirps must be an integer >= 2")
    if not isinstance(samples_per_chirp, int) or samples_per_chirp < 4:
        raise ValueError("samples_per_chirp must be an integer >= 4")
    if not math.isfinite(sample_rate_hz) or sample_rate_hz <= 0:
        raise ValueError("sample_rate_hz must be positive")

    waveform = config.waveform
    if not waveform.ramp_active or waveform.slope_hz_per_s <= 0:
        raise ValueError(
            "range/Doppler analysis requires an up-ramp with a non-zero slope"
        )
    chirp_duration_ns = waveform.chirp_duration_ns
    sample_period_float = 1e9 / sample_rate_hz
    sample_period_ns = int(round(sample_period_float))
    if sample_period_ns < 1 or abs(sample_period_float - sample_period_ns) > 1e-6:
        raise ValueError(
            "sample_rate_hz must give an integer nanosecond sample period"
        )
    effective_rate = 1e9 / sample_period_ns
    if samples_per_chirp * sample_period_ns > chirp_duration_ns:
        raise ValueError(
            f"{samples_per_chirp} samples at {effective_rate / 1e6:.6f} MHz "
            f"do not fit in a {chirp_duration_ns} ns chirp"
        )

    plan = waveform.plan()
    radar = RadarModel(config)
    receiver = config.receiver
    bias_uv = receiver.effective_bias_uv
    vref_uv = receiver.vref_uv

    # Start the RF source well before acquisition so every retarded time is
    # valid.  A multiple of the chirp period keeps the ramp aligned with
    # chirp 0 starting at index 0.
    if warmup_chirps is None:
        max_distance = 0.0
        total_s = chirps * chirp_duration_ns * 1e-9
        for scatterer in config.scatterers:
            if not scatterer.enabled:
                continue
            position = scatterer.position_at(0.0)
            max_distance = max(
                max_distance,
                math.dist(position, config.tx.position_m),
                math.dist(position, config.rx.position_m),
            )
            position = scatterer.position_at(total_s)
            max_distance = max(
                max_distance,
                math.dist(position, config.tx.position_m),
                math.dist(position, config.rx.position_m),
            )
        max_delay_ns = 2.0 * max_distance / C_LIGHT * 1e9
        warmup_chirps = int(math.ceil(max_delay_ns / chirp_duration_ns)) + 3
    warmup_chirps = max(1, int(warmup_chirps))
    rf = PlannedRF(
        plan,
        start_time_ns=-warmup_chirps * chirp_duration_ns,
    )

    samples: list[list[float]] = []
    for chirp_index in range(chirps):
        chirp_start_ns = chirp_index * chirp_duration_ns
        row: list[float] = []
        for sample_index in range(samples_per_chirp):
            timestamp_ns = chirp_start_ns + sample_index * sample_period_ns
            result = radar.adc_voltage_uv(timestamp_ns, rf, rf_on=True)
            if quantize:
                row.append(_quantize_12bit(result.voltage_uv, vref_uv))
            else:
                row.append(result.voltage_uv - bias_uv)
        samples.append(row)

    return _process_acquisition(
        config,
        samples,
        sample_rate_hz=effective_rate,
        sample_period_ns=sample_period_ns,
        chirp_duration_ns=chirp_duration_ns,
        quantized=quantize,
        range_fft_size=range_fft_size,
        doppler_fft_size=doppler_fft_size,
        max_detections=max_detections,
        detection_threshold_db=detection_threshold_db,
    )


def _process_acquisition(
    config: SimulationConfig,
    samples: list[list[float]],
    *,
    sample_rate_hz: float,
    sample_period_ns: int,
    chirp_duration_ns: int,
    quantized: bool,
    range_fft_size: int | None,
    doppler_fft_size: int | None,
    max_detections: int,
    detection_threshold_db: float,
) -> Acquisition:
    waveform = config.waveform
    chirps = len(samples)
    samples_per_chirp = len(samples[0]) if chirps else 0
    if samples_per_chirp == 0:
        raise ValueError("empty acquisition")

    range_fast = hann_window(samples_per_chirp)
    doppler_window = hann_window(chirps)
    range_size = range_fft_size or next_power_of_two(2 * samples_per_chirp)
    doppler_size = doppler_fft_size or next_power_of_two(2 * chirps)
    range_size = max(range_size, samples_per_chirp)
    doppler_size = max(doppler_size, chirps)
    if range_size & (range_size - 1) or doppler_size & (doppler_size - 1):
        raise ValueError("FFT sizes must be powers of two")

    # fast-time range FFT of every chirp, only positive frequencies
    range_bins = range_size // 2 + 1
    range_spectra: list[list[complex]] = []
    for row in samples:
        windowed = [
            complex(row[index] * range_fast[index], 0.0)
            for index in range(samples_per_chirp)
        ]
        spectrum = fft(_pad(windowed, range_size))
        range_spectra.append(spectrum[:range_bins])

    # slow-time Doppler FFT for each range bin; order bins from negative to
    # positive Doppler so plots and peak indices have natural axes
    doppler_half = doppler_size // 2
    doppler_bins = doppler_size
    map_complex = [[0j] * range_bins for _ in range(doppler_bins)]
    for range_index in range(range_bins):
        slow = [
            range_spectra[chirp][range_index] * doppler_window[chirp]
            for chirp in range(chirps)
        ]
        doppler_spectrum = fft(_pad(slow, doppler_size))
        for sorted_index in range(doppler_bins):
            original = (sorted_index + doppler_half) % doppler_bins
            map_complex[sorted_index][range_index] = doppler_spectrum[original]

    max_magnitude = 0.0
    for row in map_complex:
        for value in row:
            magnitude = abs(value)
            if magnitude > max_magnitude:
                max_magnitude = magnitude
    if max_magnitude <= _TINY:
        max_magnitude = _TINY
    map_db = [
        [
            20.0 * math.log10(max(abs(value), _TINY) / max_magnitude)
            for value in row
        ]
        for row in map_complex
    ]

    slope = waveform.slope_hz_per_s
    range_bin_hz = sample_rate_hz / range_size
    # Slow-time sampling period is the chirp duration, not the ADC sample
    # period.
    doppler_bin_hz = 1.0 / (doppler_size * chirp_duration_ns * 1e-9)
    range_axis = [
        C_LIGHT * (index * range_bin_hz) / (2.0 * slope)
        for index in range(range_bins)
    ]
    velocity_axis = [
        (index - doppler_half) * doppler_bin_hz * (C_LIGHT / _centre_frequency_hz(waveform)) / 2.0
        for index in range(doppler_bins)
    ]

    detections = _find_detections(
        map_db, range_bin_hz, doppler_bin_hz, slope,
        _centre_frequency_hz(waveform), range_bins=range_bins,
        max_detections=max_detections,
        threshold_db=detection_threshold_db,
    )

    bandwidth = waveform.sweep_bandwidth_hz
    range_resolution = C_LIGHT / (2.0 * bandwidth) if bandwidth > 0 else math.inf
    doppler_resolution = 1.0 / (chirps * chirp_duration_ns * 1e-9)
    velocity_resolution = (
        doppler_resolution * (C_LIGHT / _centre_frequency_hz(waveform)) / 2.0
    )
    max_range = C_LIGHT * (sample_rate_hz / 2.0) / (2.0 * slope)
    max_slow_time_hz = 1.0 / (2.0 * chirp_duration_ns * 1e-9)
    max_velocity = (
        max_slow_time_hz * (C_LIGHT / _centre_frequency_hz(waveform)) / 2.0
    )
    return Acquisition(
        samples_uv=samples,
        chirps=chirps,
        samples_per_chirp=samples_per_chirp,
        sample_rate_hz=sample_rate_hz,
        sample_period_ns=sample_period_ns,
        chirp_duration_ns=chirp_duration_ns,
        range_m=range_axis,
        velocity_mps=velocity_axis,
        map_db=map_db,
        detections=detections,
        range_resolution_m=range_resolution,
        velocity_resolution_mps=velocity_resolution,
        max_range_m=max_range,
        max_velocity_mps=max_velocity,
        quantized=quantized,
    )


def _centre_frequency_hz(waveform) -> float:
    return 0.5 * (waveform.start_frequency_hz + waveform.stop_frequency_hz)


def _parabolic_offset(left: float, centre: float, right: float) -> float:
    denominator = left - 2.0 * centre + right
    if denominator >= -1e-12:
        return 0.0
    offset = 0.5 * (left - right) / denominator
    return max(-0.5, min(0.5, offset))


def _find_detections(
    map_db: list[list[float]],
    range_bin_hz: float,
    doppler_bin_hz: float,
    slope: float,
    centre_frequency_hz: float,
    *,
    range_bins: int,
    max_detections: int,
    threshold_db: float,
) -> list[Detection]:
    doppler_bins = len(map_db)
    candidates: list[tuple[float, int, int]] = []
    for d_index in range(doppler_bins):
        for r_index in range(1, range_bins):
            value = map_db[d_index][r_index]
            if value < threshold_db:
                continue
            is_peak = True
            for dd in (-1, 0, 1):
                nd = d_index + dd
                if not (0 <= nd < doppler_bins):
                    continue
                for dr in (-1, 0, 1):
                    if dd == 0 and dr == 0:
                        continue
                    nr = r_index + dr
                    if not (0 <= nr < range_bins):
                        continue
                    if map_db[nd][nr] > value:
                        is_peak = False
                        break
                if not is_peak:
                    break
            if is_peak:
                candidates.append((value, d_index, r_index))
    candidates.sort(reverse=True)

    wavelength = C_LIGHT / centre_frequency_hz
    detections: list[Detection] = []
    for value, d_index, r_index in candidates:
        # Suppress mainlobe shoulders using a small 2-D exclusion radius.
        if any(
            abs(d_index - existing.doppler_bin) <= 1
            and abs(r_index - existing.range_bin) <= 1
            for existing in detections
        ):
            continue
        r_left = map_db[d_index][r_index - 1]
        r_centre = map_db[d_index][r_index]
        r_right = (
            map_db[d_index][r_index + 1]
            if r_index + 1 < range_bins else r_centre
        )
        d_left = map_db[(d_index - 1) % doppler_bins][r_index]
        d_centre = map_db[d_index][r_index]
        d_right = map_db[(d_index + 1) % doppler_bins][r_index]
        r_offset = _parabolic_offset(r_left, r_centre, r_right)
        d_offset = _parabolic_offset(d_left, d_centre, d_right)

        doppler_coordinate = (d_index + d_offset) - doppler_bins / 2.0
        doppler_hz = doppler_coordinate * doppler_bin_hz
        velocity = doppler_hz * wavelength / 2.0
        beat_hz = (r_index + r_offset) * range_bin_hz
        # The fast-time beat contains both range and Doppler; remove Doppler
        # to recover range.
        range_m = C_LIGHT * (beat_hz - doppler_hz) / (2.0 * slope)
        detections.append(
            Detection(
                range_m=range_m,
                velocity_mps=velocity,
                level_db=value,
                range_bin=r_index,
                doppler_bin=d_index,
            )
        )
        if len(detections) >= max_detections:
            break
    return detections


__all__ = [
    "Acquisition",
    "Detection",
    "fft",
    "hann_window",
    "ifft",
    "next_power_of_two",
    "simulate_acquisition",
]
