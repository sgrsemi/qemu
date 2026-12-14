# SPDX-License-Identifier: GPL-2.0-or-later
"""Configuration model for the Tasman FMCW radar ambience simulator.

The model is deliberately assembled from small, replaceable pieces:

* :class:`WaveformConfig` mirrors the RFPLL register settings and derives the
  chirp/frequency-waveform numbers used for prediction and analysis.
* :class:`ReceiverConfig` contains the RF link budget and ADC scaling.
* :class:`AntennaElement` is one antenna element.  A 1T1R radar is simply one
  TX and one RX element; adding elements turns the same code into a MIMO
  array.  An optional ``pattern`` object can add angle-dependent gain/phase.
* :class:`PointScatterer` is a point target/clutter source.  Its position is a
  quadratic function of time, so stationary clutter and constant-velocity (or
  accelerating) targets share one implementation.
* :class:`SimulationConfig` ties these together and selects the TX/RX element
  pair used by the single ADC channel.

All values are immutable.  A configuration can be read/written as JSON with
:func:`load_config` and :func:`save_config`.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field, fields, replace
from pathlib import Path
from typing import Any, Mapping, Sequence

C_LIGHT = 299_792_458.0
"""Speed of light in vacuum, m/s."""

Z0_OHM = 50.0
"""Reference impedance used to convert received power to a voltage."""

K_BOLTZMANN = 1.380649e-23

Q25 = 1 << 25
FRAC_MAX = Q25 - 1
INT_MAX = (1 << 12) - 1
STEP_MAX = (1 << 20) - 1
DEVIATION_MIN = -(1 << 31)
DEVIATION_MAX = (1 << 31) - 1

CONFIG_FORMAT = "tasman-radar-sim"
CONFIG_VERSION = 1


class ConfigError(ValueError):
    """Raised for an invalid or inconsistently specified configuration."""


def _finite(value: float, name: str) -> float:
    try:
        result = float(value)
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"{name} must be a number") from exc
    if not math.isfinite(result):
        raise ConfigError(f"{name} must be finite")
    return result


def _vec3(value: Sequence[float], name: str) -> tuple[float, float, float]:
    if isinstance(value, (str, bytes)) or not hasattr(value, "__len__"):
        raise ConfigError(f"{name} must be three numbers")
    items = list(value)
    if len(items) != 3:
        raise ConfigError(f"{name} must be three numbers")
    return tuple(_finite(item, f"{name}[{index}]") for index, item in enumerate(items))  # type: ignore[return-value]


def _bool(value: Any, name: str) -> bool:
    if not isinstance(value, bool):
        raise ConfigError(f"{name} must be true or false")
    return value


def _int_range(value: Any, name: str, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"{name} must be an integer")
    if not low <= value <= high:
        raise ConfigError(f"{name} must be in {low}..{high}, got {value}")
    return value


def _as_tuple(value: Any, name: str) -> tuple[Any, ...]:
    if isinstance(value, (str, bytes)) or not isinstance(value, (list, tuple)):
        raise ConfigError(f"{name} must be a list")
    return tuple(value)


# ---------------------------------------------------------------------------
# PLL waveform
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class RFPLLPlan:
    """The divider sawtooth the RFPLL is programmed to emit.

    ``divider_q25(index)`` is the divider in units of 2^-25 for reference
    sample ``index`` after the PLL was enabled.  ``length == 1`` with a zero
    step represents a stationary PLL.
    """

    period_ns: int
    base_q25: int
    step_q25: int
    length: int = 1

    def __post_init__(self) -> None:
        if self.period_ns <= 0:
            raise ConfigError("reference period must be positive")
        if self.length <= 0:
            raise ConfigError("RFPLL pattern length must be positive")

    @property
    def f_ref_hz(self) -> float:
        return 1e9 / self.period_ns

    @property
    def is_ramp(self) -> bool:
        return self.step_q25 != 0 and self.length > 1

    def divider_q25(self, index: int | float) -> float:
        if self.step_q25 == 0:
            return float(self.base_q25)
        if self.length <= 1:
            return float(self.base_q25)
        if isinstance(index, int):
            phase_index = index % self.length
        else:
            phase_index = math.fmod(index, self.length)
        return float(self.base_q25) + phase_index * self.step_q25

    def frequency_hz(self, index: int | float) -> float:
        return self.divider_q25(index) * self.f_ref_hz / Q25

    def replace(self, **changes: Any) -> "RFPLLPlan":
        return replace(self, **changes)


@dataclass(frozen=True)
class WaveformConfig:
    """RFPLL register settings plus prediction/time-sync options."""

    f_ref_hz: float = 40_000_000.0
    int_value: int = 600
    frac_value: int = 0
    deviation_word: int = 0
    step_word: int = 0
    ramp_on: bool = False
    use_plan_for_prediction: bool = True
    pll_batch_size: int = 256

    def __post_init__(self) -> None:
        f_ref = _finite(self.f_ref_hz, "f_ref_hz")
        if f_ref <= 0 or f_ref > 1e9:
            raise ConfigError("f_ref_hz must be in (0, 1e9]")
        period = 1e9 / f_ref
        if abs(period - round(period)) > 1e-6 or round(period) < 1:
            raise ConfigError(
                "f_ref_hz must divide 1 GHz so that every reference cycle "
                "is an integer number of nanoseconds"
            )
        _int_range(self.int_value, "int_value", 0, INT_MAX)
        _int_range(self.frac_value, "frac_value", 0, FRAC_MAX)
        _int_range(self.deviation_word, "deviation_word",
                   DEVIATION_MIN, DEVIATION_MAX)
        _int_range(self.step_word, "step_word", 0, STEP_MAX)
        _bool(self.ramp_on, "ramp_on")
        _bool(self.use_plan_for_prediction, "use_plan_for_prediction")
        _int_range(self.pll_batch_size, "pll_batch_size", 1, 1024)

    # -- derived values -------------------------------------------------
    @property
    def period_ns(self) -> int:
        return int(round(1e9 / self.f_ref_hz))

    @property
    def base_q25(self) -> int:
        return (self.int_value << 25) + self.frac_value

    @property
    def pattern_length(self) -> int:
        if self.ramp_on and self.step_word > 0:
            return self.step_word
        return 1

    @property
    def step_q25(self) -> int:
        if self.ramp_on and self.step_word > 0:
            return self.deviation_word
        return 0

    @property
    def ramp_active(self) -> bool:
        return self.pattern_length > 1 and self.step_q25 != 0

    def plan(self) -> RFPLLPlan:
        """Return the programmed divider sequence (ignoring auto-learn)."""

        return RFPLLPlan(
            period_ns=self.period_ns,
            base_q25=self.base_q25,
            step_q25=self.step_q25,
            length=self.pattern_length,
        )

    def prediction_plan(self) -> RFPLLPlan | None:
        return self.plan() if self.use_plan_for_prediction else None

    @property
    def start_frequency_hz(self) -> float:
        return self.base_q25 * self.f_ref_hz / Q25

    @property
    def frequency_step_hz(self) -> float:
        return self.step_q25 * self.f_ref_hz / Q25

    @property
    def stop_frequency_hz(self) -> float:
        if self.pattern_length <= 1:
            return self.start_frequency_hz
        return self.start_frequency_hz + (self.pattern_length - 1) * self.frequency_step_hz

    @property
    def span_hz(self) -> float:
        return abs(self.stop_frequency_hz - self.start_frequency_hz)

    @property
    def chirp_duration_ns(self) -> int:
        return self.pattern_length * self.period_ns

    @property
    def chirp_duration_s(self) -> float:
        return self.chirp_duration_ns * 1e-9

    @property
    def slope_hz_per_s(self) -> float:
        if not self.ramp_active:
            return 0.0
        return self.frequency_step_hz / (self.period_ns * 1e-9)

    @property
    def sweep_bandwidth_hz(self) -> float:
        """Effective swept bandwidth over one chirp (slope * duration)."""

        return abs(self.slope_hz_per_s) * self.chirp_duration_s

    @property
    def rf_holdover_ns(self) -> int:
        """How old the newest RFPLL sample may be while the PLL is streaming.

        QEMU emits RFPLL samples in batches, so at an arbitrary virtual time
        the newest divider can be up to ``batch-size`` reference cycles old.
        The ADC handler uses this tolerance to decide whether the LO is still
        running before extrapolating dividers into the ADC prefetch window.
        """

        return max(4 * self.period_ns,
                   (self.pll_batch_size + 2) * self.period_ns)

    def replace(self, **changes: Any) -> "WaveformConfig":
        return replace(self, **changes)

    def to_dict(self) -> dict[str, Any]:
        return {
            "f_ref_hz": self.f_ref_hz,
            "int_value": self.int_value,
            "frac_value": self.frac_value,
            "deviation_word": self.deviation_word,
            "step_word": self.step_word,
            "ramp_on": self.ramp_on,
            "use_plan_for_prediction": self.use_plan_for_prediction,
            "pll_batch_size": self.pll_batch_size,
        }


# ---------------------------------------------------------------------------
# Receiver / link budget
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ReceiverConfig:
    """RX chain, radar link budget and ADC electrical interface.

    ``tx_power_dbm`` is the power delivered by the transmitter.  Antenna gains
    live on the antenna elements.  ``chain_gain_db`` is the RF-to-ADC voltage
    gain (LNA, mixer, IF amplifier and driver), and ``system_loss_db`` is an
    additional two-way loss applied to the radar equation.  The ADC voltage is

        V_adc(t) = bias + IF(t) + noise(t)

    in microvolts.  ``bias_uv == None`` means Vref/2, matching the usual
    mid-rail ADC bias.  The 12-bit conversion itself is performed by QEMU's
    ADC model; the simulator only supplies the voltage.
    """

    tx_power_dbm: float = 10.0
    chain_gain_db: float = 70.0
    system_loss_db: float = 0.0
    noise_figure_db: float = 10.0
    noise_bandwidth_hz: float = 5_000_000.0
    noise_enabled: bool = True
    noise_temperature_k: float = 290.0
    seed: int = 1234
    vref_uv: float = 1_200_000.0
    bias_uv: float | None = None
    impedance_ohm: float = 50.0

    def __post_init__(self) -> None:
        for name in ("tx_power_dbm", "chain_gain_db", "noise_figure_db",
                     "noise_bandwidth_hz", "noise_temperature_k",
                     "vref_uv", "impedance_ohm"):
            _finite(getattr(self, name), name)
        loss = _finite(self.system_loss_db, "system_loss_db")
        if loss < 0:
            raise ConfigError("system_loss_db must not be negative")
        if self.noise_figure_db < 0:
            raise ConfigError("noise_figure_db must not be negative")
        if self.noise_bandwidth_hz <= 0:
            raise ConfigError("noise_bandwidth_hz must be positive")
        if self.noise_temperature_k <= 0:
            raise ConfigError("noise_temperature_k must be positive")
        if self.vref_uv <= 0:
            raise ConfigError("vref_uv must be positive")
        if self.impedance_ohm <= 0:
            raise ConfigError("impedance_ohm must be positive")
        _bool(self.noise_enabled, "noise_enabled")
        if isinstance(self.seed, bool) or not isinstance(self.seed, int):
            raise ConfigError("seed must be an integer")
        if self.seed < 0:
            raise ConfigError("seed must not be negative")
        if self.bias_uv is not None:
            _finite(self.bias_uv, "bias_uv")

    @property
    def effective_bias_uv(self) -> float:
        if self.bias_uv is not None:
            return float(self.bias_uv)
        return self.vref_uv / 2.0

    @property
    def chain_voltage_gain(self) -> float:
        return 10.0 ** (self.chain_gain_db / 20.0)

    @property
    def chain_power_gain(self) -> float:
        return 10.0 ** (self.chain_gain_db / 10.0)

    @property
    def system_loss_linear(self) -> float:
        return 10.0 ** (-self.system_loss_db / 10.0)

    @property
    def tx_power_watts(self) -> float:
        return 10.0 ** ((self.tx_power_dbm - 30.0) / 10.0)

    def noise_sigma_uv(self) -> float:
        """RMS receiver noise at the ADC input, in microvolts."""

        if not self.noise_enabled:
            return 0.0
        noise_power = (
            K_BOLTZMANN
            * self.noise_temperature_k
            * self.noise_bandwidth_hz
            * 10.0 ** (self.noise_figure_db / 10.0)
            * self.chain_power_gain
        )
        return math.sqrt(noise_power * self.impedance_ohm) * 1e6

    def replace(self, **changes: Any) -> "ReceiverConfig":
        return replace(self, **changes)

    def to_dict(self) -> dict[str, Any]:
        return {
            "tx_power_dbm": self.tx_power_dbm,
            "chain_gain_db": self.chain_gain_db,
            "system_loss_db": self.system_loss_db,
            "noise_figure_db": self.noise_figure_db,
            "noise_bandwidth_hz": self.noise_bandwidth_hz,
            "noise_enabled": self.noise_enabled,
            "noise_temperature_k": self.noise_temperature_k,
            "seed": self.seed,
            "vref_uv": self.vref_uv,
            "bias_uv": self.bias_uv,
            "impedance_ohm": self.impedance_ohm,
        }


# ---------------------------------------------------------------------------
# Antennas and scatterers
# ---------------------------------------------------------------------------


class AntennaPattern:
    """Extension point for angle-dependent element gain and phase.

    The default implementation is isotropic: the total element gain is the
    ``gain_dbi`` stored on the element and the pattern phase is zero.  A
    subclass may override either method; ``direction`` is a unit vector in the
    radar coordinate frame pointing from the antenna to the scatterer.
    """

    def gain_db(self, direction: tuple[float, float, float]) -> float:
        return 0.0

    def phase_rad(self, direction: tuple[float, float, float]) -> float:
        return 0.0


@dataclass(frozen=True)
class AntennaElement:
    name: str = "ANT"
    position_m: tuple[float, float, float] = (0.0, 0.0, 0.0)
    gain_dbi: float = 0.0
    phase_deg: float = 0.0
    enabled: bool = True
    pattern: AntennaPattern | None = field(default=None, compare=False,
                                          repr=False)

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name.strip():
            raise ConfigError("antenna name must be a non-empty string")
        object.__setattr__(self, "position_m", _vec3(self.position_m,
                                                     f"{self.name}.position_m"))
        _finite(self.gain_dbi, f"{self.name}.gain_dbi")
        _finite(self.phase_deg, f"{self.name}.phase_deg")
        _bool(self.enabled, f"{self.name}.enabled")

    @property
    def phase_rad(self) -> float:
        return math.radians(self.phase_deg)

    def gain_db_towards(self, direction: tuple[float, float, float]) -> float:
        if not self.enabled:
            return -math.inf
        extra = self.pattern.gain_db(direction) if self.pattern else 0.0
        return self.gain_dbi + extra

    def phase_rad_towards(self, direction: tuple[float, float, float]) -> float:
        extra = self.pattern.phase_rad(direction) if self.pattern else 0.0
        return self.phase_rad + extra

    def replace(self, **changes: Any) -> "AntennaElement":
        return replace(self, **changes)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "position_m": list(self.position_m),
            "gain_dbi": self.gain_dbi,
            "phase_deg": self.phase_deg,
            "enabled": self.enabled,
        }


@dataclass(frozen=True)
class PointScatterer:
    """A point target or clutter source.

    Position follows ``p(t) = p0 + v t + 0.5 a t^2`` with time in seconds.
    ``kind`` is informational (``target`` or ``clutter``): both are processed
    by the same EM path.  Stationary clutter is just a scatterer with zero
    velocity.  For extended targets, subclasses can override
    :meth:`position_at` and :meth:`rcs_at`, or several point scatterers can be
    listed.
    """

    name: str = "target"
    position_m: tuple[float, float, float] = (10.0, 0.0, 0.0)
    velocity_mps: tuple[float, float, float] = (0.0, 0.0, 0.0)
    acceleration_mps2: tuple[float, float, float] = (0.0, 0.0, 0.0)
    rcs_m2: float = 1.0
    phase_deg: float = 0.0
    kind: str = "target"
    enabled: bool = True

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name.strip():
            raise ConfigError("scatterer name must be a non-empty string")
        object.__setattr__(self, "position_m", _vec3(self.position_m,
                                                     f"{self.name}.position_m"))
        object.__setattr__(self, "velocity_mps", _vec3(self.velocity_mps,
                                                       f"{self.name}.velocity_mps"))
        object.__setattr__(self, "acceleration_mps2",
                           _vec3(self.acceleration_mps2,
                                 f"{self.name}.acceleration_mps2"))
        rcs = _finite(self.rcs_m2, f"{self.name}.rcs_m2")
        if rcs < 0:
            raise ConfigError(f"{self.name}.rcs_m2 must not be negative")
        _finite(self.phase_deg, f"{self.name}.phase_deg")
        if self.kind not in ("target", "clutter"):
            raise ConfigError(f"{self.name}.kind must be 'target' or 'clutter'")
        _bool(self.enabled, f"{self.name}.enabled")

    def position_at(self, t_s: float) -> tuple[float, float, float]:
        half_a_t2 = 0.5 * t_s * t_s
        return tuple(  # type: ignore[return-value]
            self.position_m[i] + self.velocity_mps[i] * t_s
            + self.acceleration_mps2[i] * half_a_t2
            for i in range(3)
        )

    def velocity_at(self, t_s: float) -> tuple[float, float, float]:
        return tuple(  # type: ignore[return-value]
            self.velocity_mps[i] + self.acceleration_mps2[i] * t_s
            for i in range(3)
        )

    def rcs_at(self, t_s: float) -> float:
        return self.rcs_m2

    def phase_rad_at(self, t_s: float) -> float:
        return math.radians(self.phase_deg)

    def replace(self, **changes: Any) -> "PointScatterer":
        return replace(self, **changes)

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "position_m": list(self.position_m),
            "velocity_mps": list(self.velocity_mps),
            "acceleration_mps2": list(self.acceleration_mps2),
            "rcs_m2": self.rcs_m2,
            "phase_deg": self.phase_deg,
            "kind": self.kind,
            "enabled": self.enabled,
        }


# ---------------------------------------------------------------------------
# Complete simulation configuration
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SimulationConfig:
    waveform: WaveformConfig = field(default_factory=WaveformConfig)
    receiver: ReceiverConfig = field(default_factory=ReceiverConfig)
    tx_antennas: tuple[AntennaElement, ...] = field(
        default_factory=lambda: (AntennaElement("TX0"),)
    )
    rx_antennas: tuple[AntennaElement, ...] = field(
        default_factory=lambda: (AntennaElement("RX0"),)
    )
    scatterers: tuple[PointScatterer, ...] = field(
        default_factory=lambda: (PointScatterer("target"),)
    )
    channel_tx: int = 0
    channel_rx: int = 0

    def __post_init__(self) -> None:
        if not isinstance(self.waveform, WaveformConfig):
            raise ConfigError("waveform must be a WaveformConfig")
        if not isinstance(self.receiver, ReceiverConfig):
            raise ConfigError("receiver must be a ReceiverConfig")
        tx = _as_tuple(self.tx_antennas, "tx_antennas")
        rx = _as_tuple(self.rx_antennas, "rx_antennas")
        scatterers = _as_tuple(self.scatterers, "scatterers")
        if not tx:
            raise ConfigError("at least one TX antenna is required")
        if not rx:
            raise ConfigError("at least one RX antenna is required")
        for antenna in (*tx, *rx):
            if not isinstance(antenna, AntennaElement):
                raise ConfigError("antennas must be AntennaElement instances")
        for scatterer in scatterers:
            if not isinstance(scatterer, PointScatterer):
                raise ConfigError("scatterers must be PointScatterer instances")
        object.__setattr__(self, "tx_antennas", tx)
        object.__setattr__(self, "rx_antennas", rx)
        object.__setattr__(self, "scatterers", scatterers)
        _int_range(self.channel_tx, "channel_tx", 0, len(tx) - 1)
        _int_range(self.channel_rx, "channel_rx", 0, len(rx) - 1)

    @property
    def tx(self) -> AntennaElement:
        return self.tx_antennas[self.channel_tx]

    @property
    def rx(self) -> AntennaElement:
        return self.rx_antennas[self.channel_rx]

    def replace(self, **changes: Any) -> "SimulationConfig":
        return replace(self, **changes)

    def to_dict(self) -> dict[str, Any]:
        return {
            "format": CONFIG_FORMAT,
            "version": CONFIG_VERSION,
            "waveform": self.waveform.to_dict(),
            "receiver": self.receiver.to_dict(),
            "antennas": {
                "tx": [a.to_dict() for a in self.tx_antennas],
                "rx": [a.to_dict() for a in self.rx_antennas],
            },
            "scatterers": [s.to_dict() for s in self.scatterers],
            "channel": {"tx": self.channel_tx, "rx": self.channel_rx},
        }


def default_config() -> SimulationConfig:
    """A small, useful 24 GHz range/Doppler scene.

    The waveform matches the RFPLL documentation example: 24 GHz carrier,
    100 MHz sweep over 256 reference cycles (6.4 us at 40 MHz).  The scene
    contains one moving target and one static clutter source.
    """

    waveform = WaveformConfig(
        f_ref_hz=40_000_000.0,
        int_value=600,
        frac_value=0,
        deviation_word=327680,
        step_word=256,
        ramp_on=True,
        use_plan_for_prediction=True,
        pll_batch_size=256,
    )
    receiver = ReceiverConfig()
    return SimulationConfig(
        waveform=waveform,
        receiver=receiver,
        tx_antennas=(AntennaElement("TX0", (0.0, 0.0, 0.0), 6.0),),
        rx_antennas=(AntennaElement("RX0", (0.0, 0.0, 0.0), 6.0),),
        scatterers=(
            PointScatterer(
                name="Car",
                position_m=(10.0, 0.0, 0.0),
                velocity_mps=(30.0, 0.0, 0.0),
                rcs_m2=10.0,
                kind="target",
            ),
            PointScatterer(
                name="Wall",
                position_m=(25.0, 0.0, 0.0),
                velocity_mps=(0.0, 0.0, 0.0),
                rcs_m2=20.0,
                kind="clutter",
            ),
        ),
        channel_tx=0,
        channel_rx=0,
    )


# ---------------------------------------------------------------------------
# JSON helpers
# ---------------------------------------------------------------------------


def _require_mapping(value: Any, name: str) -> Mapping[str, Any]:
    if not isinstance(value, Mapping):
        raise ConfigError(f"{name} must be an object")
    return value


def _section(data: Mapping[str, Any], key: str, section_name: str,
             cls: type) -> dict[str, Any]:
    raw = _require_mapping(data.get(key, {}), section_name)
    allowed = {f.name for f in fields(cls)}
    unknown = set(raw) - allowed
    if unknown:
        raise ConfigError(
            f"unknown field(s) in {section_name}: {', '.join(sorted(unknown))}"
        )
    return dict(raw)


def _build(cls: type, values: Mapping[str, Any], section_name: str) -> Any:
    try:
        return cls(**values)
    except ConfigError:
        raise
    except (TypeError, ValueError) as exc:
        raise ConfigError(f"invalid {section_name}: {exc}") from exc


def _antenna_from_dict(data: Any, name: str) -> AntennaElement:
    obj = _require_mapping(data, name)
    allowed = {f.name for f in fields(AntennaElement)} - {"pattern"}
    unknown = set(obj) - allowed
    if unknown:
        raise ConfigError(
            f"unknown field(s) in {name}: {', '.join(sorted(unknown))}"
        )
    return _build(AntennaElement, obj, name)


def _scatterer_from_dict(data: Any, name: str) -> PointScatterer:
    obj = _require_mapping(data, name)
    allowed = {f.name for f in fields(PointScatterer)}
    unknown = set(obj) - allowed
    if unknown:
        raise ConfigError(
            f"unknown field(s) in {name}: {', '.join(sorted(unknown))}"
        )
    return _build(PointScatterer, obj, name)


def config_from_dict(data: Mapping[str, Any]) -> SimulationConfig:
    """Build a :class:`SimulationConfig` from a decoded JSON object."""

    data = _require_mapping(data, "configuration")
    fmt = data.get("format", CONFIG_FORMAT)
    if fmt != CONFIG_FORMAT:
        raise ConfigError(f"configuration format must be {CONFIG_FORMAT!r}")
    version = data.get("version", CONFIG_VERSION)
    if version != CONFIG_VERSION:
        raise ConfigError(f"unsupported configuration version {version!r}")
    allowed_top = {"format", "version", "waveform", "receiver", "antennas",
                   "scatterers", "channel"}
    unknown = set(data) - allowed_top
    if unknown:
        raise ConfigError(
            f"unknown top-level field(s): {', '.join(sorted(unknown))}"
        )

    defaults = default_config()
    if "waveform" in data:
        waveform_values = _section(data, "waveform", "waveform",
                                   WaveformConfig)
        waveform = _build(WaveformConfig, waveform_values, "waveform")
    else:
        waveform = defaults.waveform
    if "receiver" in data:
        receiver_values = _section(data, "receiver", "receiver",
                                   ReceiverConfig)
        receiver = _build(ReceiverConfig, receiver_values, "receiver")
    else:
        receiver = defaults.receiver

    antennas_raw = _require_mapping(data.get("antennas", {}), "antennas")
    unknown = set(antennas_raw) - {"tx", "rx"}
    if unknown:
        raise ConfigError(
            f"unknown field(s) in antennas: {', '.join(sorted(unknown))}"
        )
    if "tx" in antennas_raw:
        tx_raw = _as_tuple(antennas_raw["tx"], "antennas.tx")
        tx = tuple(_antenna_from_dict(item, f"antennas.tx[{i}]")
                   for i, item in enumerate(tx_raw))
    else:
        tx = defaults.tx_antennas
    if "rx" in antennas_raw:
        rx_raw = _as_tuple(antennas_raw["rx"], "antennas.rx")
        rx = tuple(_antenna_from_dict(item, f"antennas.rx[{i}]")
                   for i, item in enumerate(rx_raw))
    else:
        rx = defaults.rx_antennas

    if "scatterers" in data:
        scatterers_raw = _as_tuple(data["scatterers"], "scatterers")
        scatterers = tuple(_scatterer_from_dict(item, f"scatterers[{i}]")
                           for i, item in enumerate(scatterers_raw))
    else:
        scatterers = defaults.scatterers

    channel_raw = _require_mapping(data.get("channel", {}), "channel")
    unknown = set(channel_raw) - {"tx", "rx"}
    if unknown:
        raise ConfigError(
            f"unknown field(s) in channel: {', '.join(sorted(unknown))}"
        )
    channel_tx = channel_raw.get("tx", 0)
    channel_rx = channel_raw.get("rx", 0)
    return SimulationConfig(
        waveform=waveform,
        receiver=receiver,
        tx_antennas=tx,
        rx_antennas=rx,
        scatterers=scatterers,
        channel_tx=channel_tx,
        channel_rx=channel_rx,
    )


def load_config(path: str | Path) -> SimulationConfig:
    path = Path(path)
    try:
        with path.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
    except OSError as exc:
        raise ConfigError(f"cannot read {path}: {exc}") from exc
    except json.JSONDecodeError as exc:
        raise ConfigError(f"{path} is not valid JSON: {exc}") from exc
    return config_from_dict(data)


def save_config(path: str | Path, config: SimulationConfig) -> None:
    path = Path(path)
    with path.open("w", encoding="utf-8") as handle:
        json.dump(config.to_dict(), handle, indent=2)
        handle.write("\n")
