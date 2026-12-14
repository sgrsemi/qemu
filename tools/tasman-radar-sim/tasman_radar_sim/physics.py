# SPDX-License-Identifier: GPL-2.0-or-later
"""Electromagnetic scene, RX mixer and IF/ADC voltage model.

For every scatterer the model solves the retarded-time geometry::

    t_r + (|p(t_r) - p_tx| + |p(t_r) - p_rx|) / c = t

The received voltage is scaled with the monostatic/bistatic radar equation::

    P_r = P_t G_t G_r sigma lambda^2 / ((4 pi)^3 R_tx^2 R_rx^2)

and the IF signal is the coherent difference between the VCO phase at the
receiver's current time and at the retarded emission time::

    IF(t) = Re{ sum_k A_k exp(j(phi_lo(t) - phi_lo(t_r,k) - phi_k)) }

This is exactly what an ideal real mixer followed by a low-pass filter
produces: the sum-frequency term is rejected and the difference term is the
IF beat.  Because the LO phase comes from the RFPLL divider stream, range
delay and Doppler both emerge from the same phase accumulation instead of
being patched in as separate cosine terms.  Noise is deterministic in the
pair (seed, timestamp), so a timestamp requested twice returns the same
voltage, as required by the ADC protocol.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

from .config import (
    C_LIGHT,
    AntennaElement,
    PointScatterer,
    ReceiverConfig,
    SimulationConfig,
)
from .rf_model import RFPhaseTimeline, PlannedRF

_MASK64 = (1 << 64) - 1
_FOUR_PI = 4.0 * math.pi
_FOUR_PI_CUBED = _FOUR_PI ** 3


@dataclass(frozen=True)
class SampleResult:
    """One instantaneous ADC-input voltage and the terms behind it."""

    voltage_uv: float
    if_uv: float
    noise_uv: float
    rf_active: bool
    scatterers_used: int
    phase_cycles: float | None = None


def _splitmix64(value: int) -> int:
    value = (value + 0x9E3779B97F4A7C15) & _MASK64
    value = ((value ^ (value >> 30)) * 0xBF58476D1CE4E5B9) & _MASK64
    value = ((value ^ (value >> 27)) * 0x94D049BB133111EB) & _MASK64
    return (value ^ (value >> 31)) & _MASK64


def _hash_sample(seed: int, t_ns: int, stream: int) -> int:
    value = (
        (seed & _MASK64)
        ^ ((t_ns & _MASK64) * 0x9E3779B97F4A7C15 & _MASK64)
        ^ ((stream & _MASK64) * 0xD1B54A32D192ED03 & _MASK64)
    )
    return _splitmix64(value)


def _unit(dx: float, dy: float, dz: float) -> tuple[float, float, float]:
    distance = math.sqrt(dx * dx + dy * dy + dz * dz)
    if distance <= 0.0:
        return (0.0, 1.0, 0.0)
    return (dx / distance, dy / distance, dz / distance)


class RadarModel:
    """Radar-equation and mixer model for a :class:`SimulationConfig`."""

    def __init__(self, config: SimulationConfig) -> None:
        self.config = config
        self.receiver: ReceiverConfig = config.receiver
        self.tx: AntennaElement = config.tx
        self.rx: AntennaElement = config.rx
        self._noise_sigma_uv = self.receiver.noise_sigma_uv()
        self._tx_power_w = self.receiver.tx_power_watts
        self._chain_voltage_gain = self.receiver.chain_voltage_gain
        self._system_loss = self.receiver.system_loss_linear

    @property
    def noise_sigma_uv(self) -> float:
        return self._noise_sigma_uv

    # -- deterministic receiver noise ----------------------------------
    def _noise_uv(self, t_ns: float) -> float:
        if self._noise_sigma_uv == 0.0:
            return 0.0
        timestamp = int(round(t_ns))
        h1 = _hash_sample(self.receiver.seed, timestamp, 1)
        h2 = _hash_sample(self.receiver.seed, timestamp, 2)
        # 53 random bits are enough for a double uniform in (0, 1).
        u1 = ((h1 >> 11) + 0.5) / float(1 << 53)
        u2 = ((h2 >> 11) + 0.5) / float(1 << 53)
        return self._noise_sigma_uv * math.sqrt(-2.0 * math.log(u1)) * math.cos(
            2.0 * math.pi * u2
        )

    # -- geometry ------------------------------------------------------
    @staticmethod
    def _solve_retarded(
        scatterer: PointScatterer,
        t_s: float,
        tx_position: tuple[float, float, float],
        rx_position: tuple[float, float, float],
    ) -> tuple[float, tuple[float, float, float], float, float]:
        retarded = t_s
        position = scatterer.position_at(retarded)
        d_tx = 0.0
        d_rx = 0.0
        for _ in range(8):
            position = scatterer.position_at(retarded)
            d_tx = math.dist(position, tx_position)
            d_rx = math.dist(position, rx_position)
            updated = t_s - (d_tx + d_rx) / C_LIGHT
            if abs(updated - retarded) < 1e-18:
                retarded = updated
                break
            retarded = updated
        position = scatterer.position_at(retarded)
        d_tx = math.dist(position, tx_position)
        d_rx = math.dist(position, rx_position)
        return retarded, position, d_tx, d_rx

    @staticmethod
    def _antenna(
        element: AntennaElement,
        position: tuple[float, float, float],
        target_position: tuple[float, float, float],
        distance: float,
    ) -> tuple[float, float] | None:
        if not element.enabled:
            return None
        dx = target_position[0] - position[0]
        dy = target_position[1] - position[1]
        dz = target_position[2] - position[2]
        direction = _unit(dx, dy, dz)
        gain_db = element.gain_db_towards(direction)
        if not math.isfinite(gain_db):
            return None
        gain_linear = 10.0 ** (gain_db / 10.0)
        phase_rad = element.phase_rad_towards(direction)
        return gain_linear, phase_rad

    # -- full ADC sample ------------------------------------------------
    def adc_voltage_uv(self, t_ns: float, rf: RFPhaseTimeline | PlannedRF,
                       rf_on: bool = True) -> SampleResult:
        """Return the ADC input voltage at a QEMU virtual timestamp.

        ``rf_on`` is the batch-level decision made by the stream server: it
        says whether the PLL is currently streaming, so future ADC prefetch
        timestamps may extrapolate the LO.  Individual samples can still find
        no LO (for example before the PLL's first edge or in a known gap).
        """

        bias = self.receiver.effective_bias_uv
        noise = self._noise_uv(t_ns)
        if not rf_on:
            return SampleResult(bias + noise, 0.0, noise, False, 0)

        phase_t = rf.phase_cycles(t_ns, predict=True)
        if phase_t is None:
            return SampleResult(bias + noise, 0.0, noise, False, 0)
        frequency = rf.frequency_hz(t_ns, predict=True)
        if frequency is None or frequency <= 0.0:
            return SampleResult(bias + noise, 0.0, noise, False, 0)

        tx_position = self.tx.position_m
        rx_position = self.rx.position_m
        t_s = t_ns * 1e-9

        envelope_re = 0.0
        envelope_im = 0.0
        used = 0
        for scatterer in self.config.scatterers:
            if not scatterer.enabled:
                continue
            retarded, position, d_tx, d_rx = self._solve_retarded(
                scatterer, t_s, tx_position, rx_position
            )
            # A scatterer at (or effectively at) an antenna is a contact
            # case, not a radar echo; skip rather than dividing by zero.
            if d_tx <= 1e-6 or d_rx <= 1e-6:
                continue
            rcs = scatterer.rcs_at(retarded)
            if rcs <= 0.0:
                continue
            tx_terms = self._antenna(self.tx, tx_position, position, d_tx)
            if tx_terms is None:
                continue
            rx_terms = self._antenna(self.rx, rx_position, position, d_rx)
            if rx_terms is None:
                continue
            phase_retarded = rf.phase_cycles(retarded * 1e9, predict=True)
            if phase_retarded is None:
                # The echo has not arrived yet (or the LO was off when the
                # transmitted wave would have left the antenna).
                continue
            retarded_frequency = rf.frequency_hz(retarded * 1e9, predict=True)
            if retarded_frequency is None or retarded_frequency <= 0.0:
                retarded_frequency = frequency
            wavelength = C_LIGHT / retarded_frequency

            gain_tx, phase_tx = tx_terms
            gain_rx, phase_rx = rx_terms
            received_power = (
                self._tx_power_w
                * gain_tx
                * gain_rx
                * rcs
                * wavelength * wavelength
                / (_FOUR_PI_CUBED * d_tx * d_tx * d_rx * d_rx)
                * self._system_loss
            )
            if received_power <= 0.0 or not math.isfinite(received_power):
                continue
            # Peak voltage into the ADC driver after the RF/IF chain.
            amplitude_uv = (
                math.sqrt(2.0 * received_power * self.receiver.impedance_ohm)
                * self._chain_voltage_gain
                * 1e6
            )
            total_phase_rad = (
                phase_tx + phase_rx + scatterer.phase_rad_at(retarded)
            )
            angle = 2.0 * math.pi * phase_retarded + total_phase_rad
            envelope_re += amplitude_uv * math.cos(angle)
            envelope_im -= amplitude_uv * math.sin(angle)
            used += 1

        if used == 0:
            return SampleResult(bias + noise, 0.0, noise, True, 0, phase_t)
        lo_angle = 2.0 * math.pi * phase_t
        if_uv = (
            math.cos(lo_angle) * envelope_re
            - math.sin(lo_angle) * envelope_im
        )
        return SampleResult(
            voltage_uv=bias + if_uv + noise,
            if_uv=if_uv,
            noise_uv=noise,
            rf_active=True,
            scatterers_used=used,
            phase_cycles=phase_t,
        )

    # -- convenience ----------------------------------------------------
    def expected_if_peak_uv(self, scatterer: PointScatterer,
                             t_ns: float,
                             rf: RFPhaseTimeline | PlannedRF) -> float:
        """Peak IF amplitude for one boresight scatterer at a given time.

        This is primarily a link-budget helper for the GUI/tests.  It uses the
        scatterer's position at the non-retarded time and the current LO
        frequency; it does not include occlusion or antenna pattern effects
        beyond the element gain.
        """

        t_s = t_ns * 1e-9
        position = scatterer.position_at(t_s)
        frequency = rf.frequency_hz(t_ns, predict=True)
        if frequency is None or frequency <= 0:
            return 0.0
        wavelength = C_LIGHT / frequency
        d_tx = math.dist(position, self.tx.position_m)
        d_rx = math.dist(position, self.rx.position_m)
        if d_tx <= 1e-6 or d_rx <= 1e-6:
            return 0.0
        tx_terms = self._antenna(self.tx, self.tx.position_m, position, d_tx)
        rx_terms = self._antenna(self.rx, self.rx.position_m, position, d_rx)
        if tx_terms is None or rx_terms is None:
            return 0.0
        g_tx, _ = tx_terms
        g_rx, _ = rx_terms
        received_power = (
            self._tx_power_w * g_tx * g_rx * scatterer.rcs_at(t_s)
            * wavelength * wavelength
            / (_FOUR_PI_CUBED * d_tx * d_tx * d_rx * d_rx)
            * self._system_loss
        )
        if received_power <= 0:
            return 0.0
        return (
            math.sqrt(2.0 * received_power * self.receiver.impedance_ohm)
            * self._chain_voltage_gain
            * 1e6
        )


def radar_equation_power_w(
    *,
    tx_power_dbm: float,
    tx_gain_db: float,
    rx_gain_db: float,
    rcs_m2: float,
    tx_range_m: float,
    rx_range_m: float,
    frequency_hz: float,
    system_loss_db: float = 0.0,
) -> float:
    """Standalone radar-equation helper returning received power in watts."""

    wavelength = C_LIGHT / frequency_hz
    tx_gain = 10.0 ** (tx_gain_db / 10.0)
    rx_gain = 10.0 ** (rx_gain_db / 10.0)
    tx_power = 10.0 ** ((tx_power_dbm - 30.0) / 10.0)
    loss = 10.0 ** (-system_loss_db / 10.0)
    return (
        tx_power * tx_gain * rx_gain * rcs_m2 * wavelength * wavelength
        / (_FOUR_PI_CUBED * tx_range_m * tx_range_m
           * rx_range_m * rx_range_m)
        * loss
    )


__all__ = ["RadarModel", "SampleResult", "radar_equation_power_w"]
