# Tasman FMCW radar ambience simulator

An external, Python-based model of the RF environment around the Tasman SoC.
It is the peer of the two socket interfaces already implemented in QEMU:

* **`tasman-rfpll`** streams one fractional divider per 40 MHz reference
  cycle (`TRFP`/`TRFA`).  The simulator turns it into a phase-continuous LO
  at the VCO.
* **`tasman-adc`** asks for ADC1 voltages at QEMU virtual timestamps
  (`TADC`/`TADR`).  The simulator answers with a mixed, baseband IF signal
  including radar-equation power scaling, target/clutter returns and
  receiver noise.

The program ships with a Qt 6 GUI, a headless socket server and an offline
synthetic-acquisition mode.  The signal model itself needs only the Python
standard library; PySide6 (or PyQt6) is required only for the GUI.

## Quick start

```sh
cd tools/tasman-radar-sim
python3 -m pip install PySide6          # only needed for the GUI

./tasman-radar-sim.py                   # GUI
./tasman-radar-sim.py --simulate        # offline range/Doppler demo
./tasman-radar-sim.py --headless \
    --rfpll-endpoint tcp:127.0.0.1:5555 \
    --adc-endpoint tcp:127.0.0.1:5556
```

`--headless` prints the two bound endpoints and the exact QEMU flags to
use.  A typical QEMU launch is:

```sh
qemu-system-riscv32 -M tasman_emu -display none -serial stdio \
    -icount shift=5,align=off,sleep=off \
    -kernel firmware.elf \
    -global tasman-rfpll.model=tcp:127.0.0.1:5555 \
    -global tasman-rfpll.batch-size=256 \
    -global tasman-adc.stimulus=tcp:127.0.0.1:5556
```

`-icount` is recommended: it makes the virtual-clock timestamps carried by
both protocols instruction-driven and reproducible.  The simulator does not
use host wall-clock time for any part of the signal model.

The GUI shows the same `-global` flags (with the actual ports) in its
**Stream server** group.  The **Live streams** tab shows the received LO
frequency trace and the most recent ADC batch; **Range / Doppler** runs the
same model without QEMU and displays a range-Doppler map and detections.

### QEMU/firmware prerequisites

* Firmware must program the RFPLL with the same INT/FRAC/DEVIATION0/
  STEP0/RAMP_ON values entered in the simulator if deterministic future
  prediction is required.  The GUI's default is the documentation example:
  24 GHz carrier, 100 MHz sweep over 256 reference cycles (6.4 us at
  40 MHz).
* `-global tasman-rfpll.batch-size=N` must match the simulator's
  `waveform.pll_batch_size` (default 256).  It determines how far the
  newest received divider may lag the virtual clock; see time
  synchronisation below.
* QEMU quantises the returned microvolts with the 12-bit ADC reference
  (default 1.2 V).  Keep `receiver.vref_uv` and `receiver.bias_uv` matched
  to `-global tasman-adc.vref-uv=...`.  The default bias is Vref/2.
* The simulator is always the listening server for both protocols; start
  it before QEMU (or before the firmware enables the peripherals).  A new
  RFPLL connection (or a new ADC connection made before any RFPLL connection)
  starts a new RF session, matching a QEMU reset.

## What is modelled

### Architecture

```text
                    QEMU virtual clock (ns timestamps, shared by both sockets)
                                      |
   tasman-rfpll  --TRFP divider stream-->  RFPhaseTimeline
                                       \    f = divider/2^25 * f_ref
                                        \   phase = integral(f dt)
                                         v
   tasman-adc   --TADC timestamps------>  RadarAmbience
                                         |  retarded-time geometry
                                         |  radar equation + antennas
                                         |  mixer / IF + noise
                                         v
                  <--TADR microvolts----  ADC input voltage
```

Modules:

| Module | Responsibility |
| --- | --- |
| `config.py` | Immutable waveform, receiver, antenna, scatterer and scene config; JSON load/save |
| `rf_model.py` | Divider protocol timeline, exact phase integration, sawtooth prediction, analytic `PlannedRF` |
| `physics.py` | Retarded-time scene geometry, radar equation, antennas, mixer/IF and deterministic noise |
| `analysis.py` | Pure-Python FFT, synthetic acquisition, range/Doppler processing and peak detection |
| `server.py` | Dual socket server, per-connection threads, shared lock and live statistics |
| `gui.py` | Qt configuration editor, live plots, synthetic capture view |
| `cli.py` | GUI/headless/simulate/check entry points |
| `rfpll_stream.py`, `adc_stream.py`, `protocol.py` | Version-1 protocol codecs and socket helpers |

### (a) PLL and RF backend

The RFPLL device under test already defines the divider-versus-time
stimulus.  The simulator integrates the actual divider stream rather than
inventing an ideal chirp:

```text
f_VCO(t) = divider_q25(t) / 2^25 * f_ref
phi_VCO(t) = phi0 + integral f_VCO(t) dt    [cycles]
```

One complete reference interval contributes `divider_q25 / 2^25` cycles, so
phase accumulation is done with exact integer sawtooth sums; there is no
per-sample floating-point drift.  The output is a proper RF phase/frequency
at the VCO which the RX mixer uses coherently on both the current and
retarded-time sides.  The analog loop itself (charge pump, loop filter, VCO
pulling, phase noise, lock transient) is intentionally abstract: the
RFPLL's emitted divider is the authoritative stimulus.  A different RF
source only has to provide `phase_cycles()`, `frequency_hz()` and
`is_active_at()` to replace the module.

Only the up-sawtooth mode of `tasman-rfpll` is modelled (the device itself
does not emit the other modes).  Changing INT/FRAC (base shift), restarting
the ramp, enabling the ramp from stationary, and PLL-off gaps are detected
from the stream; a correct register plan means zero corrections.

### (b) Antennas, starting from 1T1R

`SimulationConfig` contains a list of TX elements, a list of RX elements,
and selects the TX/RX pair used by the single ADC channel (`channel_tx`,
`channel_rx`).  The default scene is exactly one TX and one RX, both at the
origin, both 6 dBi, i.e. a monostatic 1T1R radar for range/Doppler.

Each `AntennaElement` has a position, a boresight gain, a feed phase and an
optional `AntennaPattern` object.  A pattern can override angle-dependent
gain (dB) and phase (radians) as a function of the unit direction from the
antenna to the scatterer.  Arrays are created simply by adding elements:
bistatic paths, per-element phase and channels are already handled by the
geometry code.  The GUI can add TX/RX rows and select a channel; simultaneous
multi-channel capture is an extension point (the ADC protocol exposes one
real channel).

### (c) Background and moving targets

A `PointScatterer` has position, velocity, acceleration, RCS, reflection
phase, an enabled flag and an informational kind (`target` or `clutter`).
Both kinds go through the same EM path, so static background clutter is just
a scatterer with zero velocity.  Position is

```text
p(t) = p0 + v t + 1/2 a t^2
```

The model supports any number of targets/clutter sources, deterministic
motion, and a causal per-scatterer echo (the echo is absent before its
round-trip delay has elapsed).  Extended targets can be built from several
points or by subclassing `PointScatterer` and overriding `position_at()`,
`rcs_at()` and `phase_rad_at()`.  Receiver thermal noise is modelled
separately with a deterministic Gaussian keyed by `(seed, timestamp)`.
Diffuse terrain scattering, shadowing, multipath and a spatial RCS map are
not built in; they fit the same scatterer/pattern extension points.

### (d) RX mixer and IF baseband

For each scatterer the retarded time is solved from the bistatic geometry:

```text
t_r + (|p(t_r) - p_tx| + |p(t_r) - p_rx|) / c = t
```

Received power uses the radar equation:

```text
P_r = P_t G_t G_r sigma lambda^2 / ((4 pi)^3 R_tx^2 R_rx^2) * L_system
```

and is converted to a peak voltage after the receiver chain.  The coherent
real mixer output (ideal low-pass, sum-frequency term rejected) is

```text
IF(t) = Re { sum_k A_k exp(j(phi_VCO(t) - phi_VCO(t_r,k) - phi_k)) }
```

`phi_k` contains the TX/RX feed phase, antenna pattern phase and target
reflection phase.  This single expression yields both the range beat
frequency (from the chirp slope in `phi_VCO`) and the Doppler shift (from
the moving retarded time); neither is added as a separate ad-hoc term.
Wavelength is evaluated from the instantaneous LO frequency.  The ADC input
voltage is `bias + IF + noise`, in microvolts.  The receiver noise RMS is

```text
sigma_n = sqrt(k T B F G_power Z0),  G_power = 10^(chain_gain_db / 10)
```

with `bias = Vref/2` by default.  QEMU performs the 12-bit clip/quantisation
for live traffic.  The ideal IF filter, image rejection and ADC analogue
non-idealities beyond noise/bias are not modelled.

### (e) Time synchronisation

Both protocols carry the QEMU **virtual clock** in nanoseconds.  Wall-clock
time never enters the model, so pausing/resuming QEMU or using `-icount`
does not shift the signal.

The important subtlety is QEMU's ADC prefetch: one `TADC` request contains
up to 64 timestamps, most of them in the future relative to the current
divider stream, and QEMU blocks its main loop waiting for `TADR`.  The model
therefore cannot wait for the matching RFPLL samples to arrive for those
future timestamps.  It resolves this explicitly:

1. The newest received divider and timestamp are authoritative for the
   current and past LO phase.
2. If the newest divider is younger than the configured batch-size
   holdover, the PLL is considered streaming.  Future ADC timestamps are
   extrapolated with the programmed RFPLL sawtooth (`use_plan_for_prediction`)
   or with a sawtooth learned from the stream (`auto-learn`).
3. When later RFPLL batches arrive, they are authoritative for subsequent
   requests; the simulator counts pattern corrections if the prediction
   differed (base shift, restart, wrap learning, ramp enable/disable).
4. If QEMU has advanced beyond the holdover without an RFPLL sample, the PLL
   is treated as disabled: the ADC reply contains only bias and receiver
   noise (no LO -> no IF).  Known PLL-off gaps inside the timeline are also
   excluded from phase queries.
5. Receiver noise is a pure function of timestamp and seed, so re-requested
   prefetch timestamps return consistent values, as the ADC protocol
   requires.

With the correct register plan and an undisturbed ramp, prediction is exact
and the correction count stays zero (the real-QEMU integration test checks
this).  Auto-learn needs to observe one wrap before it knows `STEP0_WORD`;
the GUI therefore recommends the register-plan mode unless the waveform is
intentionally unknown.  The holdover is `max(4 periods, (batch-size + 2)
periods)`; it is a heuristic for the batch lag, not a second clock.

## Configuration

JSON files contain these sections (see `examples/`):

* `format` = `"tasman-radar-sim"`, `version` = `1`.
* `waveform`: `f_ref_hz`, `int_value`, `frac_value`, `deviation_word`
  (signed Q7.25 step, QEMU `DEVIATION0_WORD`), `step_word` (QEMU
  `STEP0_WORD`), `ramp_on`, `use_plan_for_prediction`, `pll_batch_size`.
* `receiver`: `tx_power_dbm`, `chain_gain_db` (RF-to-ADC voltage gain),
  `system_loss_db` (two-way), `noise_figure_db`, `noise_bandwidth_hz`,
  `noise_enabled`, `noise_temperature_k`, `seed`, `vref_uv`, `bias_uv`
  (`null` means Vref/2), `impedance_ohm`.
* `antennas.tx` / `antennas.rx`: lists of `{name, position_m, gain_dbi,
  phase_deg, enabled}`.  Patterns are runtime objects and are not JSON
  serialised.
* `scatterers`: lists of `{name, position_m, velocity_mps,
  acceleration_mps2, rcs_m2, phase_deg, kind, enabled}`.
* `channel`: `{tx, rx}` indices into the antenna lists.

Derived waveform quantities are printed by `--check`: start/stop VCO
frequency, span, chirp duration, slope, holdover and antenna/scatterer
counts.  The config examples are:

* `examples/range_doppler_24ghz.json` — 1T1R, 24 GHz/100 MHz sawtooth, one
  30 m/s car at 10 m plus a 25 m static wall.
* `examples/stationary_24ghz.json` — CW/stationary PLL and a slow
  pedestrian; illustrates no-ramp operation (range/Doppler analysis is not
  applicable).
* `examples/array_2tx1rx_24ghz.json` — two TX elements and one RX element,
  selecting channel TX1/RX0.

## GUI

```sh
./tasman-radar-sim.py [--config FILE] [--rfpll-endpoint EP] \
    [--adc-endpoint EP] [--start]
```

The left side edits the RFPLL registers, receiver/link budget, antennas and
scene; the right side has **Live streams** (connection stats, LO frequency
trace, last ADC batch) and **Range / Doppler** (synthetic capture controls,
heatmap and detection list).  **File → Load/Save configuration** exchanges
JSON; warnings are shown for invalid values.  Endpoints are remembered with
`QSettings`.  `--start` starts the server immediately.  On a headless host
use `QT_QPA_PLATFORM=offscreen` for tests only; real interactive use needs a
display (X11 forwarding works).

## Headless and offline modes

```sh
# Serve TRFP and TADC until Ctrl-C, then print cumulative statistics.
./tasman-radar-sim.py --headless \
    --rfpll-endpoint /tmp/tasman-rfpll.sock \
    --adc-endpoint /tmp/tasman-adc.sock

# Validate config and print derived waveform/link information.
./tasman-radar-sim.py --config examples/range_doppler_24ghz.json --check

# Offline synthetic acquisition without QEMU; prints range/Doppler peaks.
./tasman-radar-sim.py --simulate --chirps 64 --samples 64 \
    --sample-rate 10000000

# Same with machine-readable JSON.
./tasman-radar-sim.py --simulate --json
```

`--simulate` evaluates the same `RadarModel` against an analytic
`PlannedRF`, starting the RF source before the first chirp so retarded
echoes are causal.  It applies 12-bit quantisation by default
(`--no-quantize` disables it) and analyses the real ADC stream by a
windowed fast-time FFT, then a slow-time FFT per range bin.  For the default
scene the strongest detections are about 10.0 m and +30 m/s (the car) and
25.0 m, 0 m/s (the wall).  Reported resolutions are
`c / (2 * B_eff)` and `lambda/2 / T_frame`; the beat frequency is corrected
for its Doppler component before converting to range.

## Embedded SDK demo

An end-to-end guest-side pipeline lives in the sibling SDK checkout at
`sdk/application/systests/rad-qemu-sim`.  The RV32 application programs the
RFPLL waveform, captures 64 chirps through ADC1 DMA, and uses the RAE FFT,
vector and 4x4 matrix operations for its 2D FFT, CA-CFAR, DBSCAN clustering
and EKF tracker before printing detections and tracks over UART.  It starts ADC first, uses `mcycle` to align the RFPLL
enable with the ADC sample-0 boundary, and lets the ADC hardware clock a
frame of chirps.  Each DMA chirp-complete interrupt launches the nonblocking
range FFT on the just-filled four-bank VRAM buffer; the RAE completion
interrupt copies the result, and the next chirp is written into the free
bank while the RAE FFT uses the other three, avoiding DMA/RAE bank
conflicts.  The accompanying `run_qemu_sim.py` starts this
simulator, boots QEMU and verifies the results against a known scene:

```sh
export PATH=/home/dhuang/opt/nuclei/gcc/bin:$PATH
cd sdk/application/systests/rad-qemu-sim
make
./run_qemu_sim.py                       # uses embedded_scene.json
```

The runner requires QEMU to be started with `-icount`; without it the
host-time virtual clock can outrun the guest while the socket model is
being serviced, starving the CPU.  The embedded README documents the
pipeline, memory map and verification criteria.

## Extending the model

* **Another RF backend**: implement the small RF source interface used by
  `RadarModel` (`phase_cycles(t, predict=...)`, `frequency_hz(...)`,
  `is_active_at(now)`).  `RFPhaseTimeline` and `PlannedRF` are the two
  existing implementations.  An analog PLL loop or phase-noise model can be
  inserted here.
* **Antenna/beam model**: subclass `AntennaPattern` and assign it to an
  `AntennaElement.pattern`; gain is added in dB and phase in radians.
* **Extended target**: subclass `PointScatterer` (or compose many points)
  and override `position_at`, `rcs_at`, `phase_rad_at`.
* **MIMO**: add TX/RX elements, use `channel_tx`/`channel_rx` per ADC
  stream, and duplicate the server/ADC connection per channel.  The present
  server serves one real ADC channel at a time, matching `tasman-adc`.
* **Analysis/UI**: `Acquisition` is a plain dataclass; a different detector
  (CFAR, coherent integration, etc.) can replace `_find_detections` without
  touching the socket model.

## Tests

From the tool directory:

```sh
python3 -m unittest discover -s tests -v
```

The GUI smoke tests skip if no Qt 6 binding is installed; the optional
`test_qemu_integration.py` runs when a `qemu-system-riscv32` build is found
(`TASMAN_QEMU` overrides the search, looking for `build-linux/`, `build/`,
`build1/` next to the tool).  That test boots a generated RV32 ELF that
programs the RFPLL and ADC, waits for both real QEMU socket streams, and
checks zero pattern corrections, no clipping and no errors.  On this
checkout it observed roughly 120k divider samples and 30k ADC samples in
under a second of host time with `-icount shift=5,align=off,sleep=off`.
The unit tests cover protocol validation, exact sawtooth phase, base
shifts/restarts/gaps, radar equation and mixer amplitude/phase, bistatic
array channels, antenna patterns, deterministic Gaussian noise, socket
server round trips, auto-learning, frame/Doppler resolution, FFT
correctness, and target/clutter detections.

## Known limitations

* Future LO values must be extrapolated because of ADC prefetch; an
  unannounced mid-prefetch PLL change cannot be known in advance.  Plan
  prediction depends on the simulator config matching the firmware.
* `is_active_at` uses the configured batch-size holdover; a PLL turned off
  immediately after a flush can still be considered active for that short
  virtual interval.
* Only one selected TX/RX channel is delivered per ADC stream; the antenna
  arrays are geometry-extensible but simultaneous MIMO acquisition is not
  multiplexed.
* The RF front end is ideal apart from link-budget scaling: no analog loop
  dynamics, phase noise, compression, image response, ADC INL/DNL, or
  antenna coupling/leakage path is modelled.
* Clutter is a set of point scatterers plus white receiver noise; no
  diffuse clutter field, occlusion or multipath.
* The synthetic analysis is an up-ramp range/Doppler demonstration, not a
  replacement for the SoC firmware's detector.  The real acquisition path
  is the socket interface; QEMU performs the ADC conversion and the guest
  firmware performs FFT/detection.
* The simulator is not a real-time-hardware emulator: QEMU blocks on each
  socket exchange, so a fast host or long capture slows virtual execution.
