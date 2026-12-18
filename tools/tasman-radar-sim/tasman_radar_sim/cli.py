# SPDX-License-Identifier: GPL-2.0-or-later
"""Command-line entry point for the Tasman FMCW radar ambience simulator."""

from __future__ import annotations

import argparse
import json
import logging
import shlex
import signal
import sys
import threading
import time
from typing import Sequence

from . import __version__
from .config import ConfigError, SimulationConfig, default_config, load_config
from .analysis import simulate_acquisition
from .server import (
    DEFAULT_ADC_ENDPOINT,
    DEFAULT_RFPLL_ENDPOINT,
    RadarStreamServer,
)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tasman-radar-sim",
        description=(
            "External FMCW radar ambience simulator for the Tasman QEMU "
            "RFPLL and ADC socket interfaces.  With no mode option the Qt "
            "GUI is opened; --headless serves the two sockets; --simulate "
            "runs an offline synthetic acquisition."
        ),
    )
    parser.add_argument("--config", metavar="JSON",
                        help="radar/waveform/receiver configuration file")
    parser.add_argument("--rfpll-endpoint", metavar="ENDPOINT",
                        help="listen endpoint for TRFP "
                             f"(default: {DEFAULT_RFPLL_ENDPOINT})")
    parser.add_argument("--adc-endpoint", metavar="ENDPOINT",
                        help="listen endpoint for TADC "
                             f"(default: {DEFAULT_ADC_ENDPOINT})")
    parser.add_argument("--headless", action="store_true",
                        help="serve both protocols without the GUI")
    parser.add_argument("--simulate", action="store_true",
                        help="run an offline synthetic acquisition and print "
                             "range/Doppler detections")
    parser.add_argument("--check", action="store_true",
                        help="validate the configuration and print derived "
                             "waveform information")
    parser.add_argument("--chirps", type=int, default=64,
                        help="simulated chirps for --simulate (default: 64)")
    parser.add_argument("--samples", type=int, default=64,
                        help="samples per chirp for --simulate (default: 64)")
    parser.add_argument("--sample-rate", type=float, default=10_000_000.0,
                        help="synthetic ADC sample rate in Hz "
                             "(default: 10 MHz)")
    parser.add_argument("--no-quantize", action="store_true",
                        help="disable 12-bit ADC quantization in --simulate")
    parser.add_argument("--json", action="store_true",
                        help="machine-readable output for --simulate/--check")
    parser.add_argument("--start", action="store_true",
                        help="GUI: start the stream server immediately")
    parser.add_argument("--version", action="version",
                        version=f"%(prog)s {__version__}")
    return parser


def _load(args: argparse.Namespace) -> SimulationConfig:
    if args.config:
        return load_config(args.config)
    return default_config()


def _waveform_info(config: SimulationConfig) -> dict[str, object]:
    waveform = config.waveform
    return {
        "f_ref_hz": waveform.f_ref_hz,
        "period_ns": waveform.period_ns,
        "start_frequency_hz": waveform.start_frequency_hz,
        "stop_frequency_hz": waveform.stop_frequency_hz,
        "span_hz": waveform.span_hz,
        "frequency_step_hz": waveform.frequency_step_hz,
        "chirp_duration_ns": waveform.chirp_duration_ns,
        "slope_hz_per_s": waveform.slope_hz_per_s,
        "sweep_bandwidth_hz": waveform.sweep_bandwidth_hz,
        "pattern_length": waveform.pattern_length,
        "ramp_active": waveform.ramp_active,
        "pll_batch_size": waveform.pll_batch_size,
        "rf_holdover_ns": waveform.rf_holdover_ns,
    }


def _print_waveform_info(config: SimulationConfig) -> None:
    info = _waveform_info(config)
    print("RFPLL / waveform")
    print(f"  reference        : {info['f_ref_hz'] / 1e6:.6f} MHz "
          f"(period {info['period_ns']} ns)")
    print(f"  VCO start / stop : {info['start_frequency_hz'] / 1e9:.9f} .. "
          f"{info['stop_frequency_hz'] / 1e9:.9f} GHz")
    print(f"  span             : {info['span_hz'] / 1e6:.6f} MHz over "
          f"{info['pattern_length']} reference cycles")
    print(f"  chirp duration   : {info['chirp_duration_ns'] / 1e3:.6f} us")
    print(f"  slope            : {info['slope_hz_per_s'] / 1e12:.6f} MHz/us")
    print(f"  holdover         : {info['rf_holdover_ns']} ns "
          f"(pll batch size {info['pll_batch_size']})")
    print(f"  antennas         : {len(config.tx_antennas)} TX x "
          f"{len(config.rx_antennas)} RX, channel "
          f"TX{config.channel_tx}/RX{config.channel_rx}")
    print(f"  scatterers       : "
          f"{sum(1 for s in config.scatterers if s.kind == 'target')} target(s), "
          f"{sum(1 for s in config.scatterers if s.kind == 'clutter')} clutter")
    print(f"  RX chain gain    : {config.receiver.chain_gain_db:.1f} dB, "
          f"noise sigma {config.receiver.noise_sigma_uv():.1f} uV rms")


def _simulation_json(config: SimulationConfig, acquisition) -> dict[str, object]:
    return {
        "waveform": _waveform_info(config),
        "chirps": acquisition.chirps,
        "samples_per_chirp": acquisition.samples_per_chirp,
        "sample_rate_hz": acquisition.sample_rate_hz,
        "quantized": acquisition.quantized,
        "range_resolution_m": acquisition.range_resolution_m,
        "velocity_resolution_mps": acquisition.velocity_resolution_mps,
        "max_range_m": acquisition.max_range_m,
        "max_velocity_mps": acquisition.max_velocity_mps,
        "detections": [
            {
                "range_m": det.range_m,
                "velocity_mps": det.velocity_mps,
                "level_db": det.level_db,
                "range_bin": det.range_bin,
                "doppler_bin": det.doppler_bin,
            }
            for det in acquisition.detections
        ],
    }


def _run_headless(config: SimulationConfig, args: argparse.Namespace) -> int:
    logging.basicConfig(level=logging.INFO,
                        format="%(levelname)s %(name)s: %(message)s")
    try:
        server = RadarStreamServer(
            config,
            rfpll_endpoint=args.rfpll_endpoint or DEFAULT_RFPLL_ENDPOINT,
            adc_endpoint=args.adc_endpoint or DEFAULT_ADC_ENDPOINT,
        )
        server.start()
    except Exception as exc:
        print(f"tasman-radar-sim: {exc}", file=sys.stderr)
        return 1

    print("Tasman radar ambience stream server")
    print(f"  RFPLL model endpoint : {server.rfpll_endpoint}")
    print(f"  ADC stimulus endpoint: {server.adc_endpoint}")
    print("QEMU flags:")
    print("  " + " ".join(shlex.quote(token)
                         for token in server.qemu_arguments()))
    print("Press Ctrl-C to stop.", flush=True)

    stopped = threading.Event()

    def _handle_signal(_signum, _frame) -> None:
        stopped.set()

    old_handlers = {}
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            old_handlers[sig] = signal.signal(sig, _handle_signal)
        except (ValueError, OSError):
            pass
    try:
        while not stopped.is_set():
            time.sleep(0.1)
    finally:
        for sig, handler in old_handlers.items():
            try:
                signal.signal(sig, handler)
            except (ValueError, OSError):
                pass
        snapshot = server.stats_snapshot()
        server.stop()
    print(
        f"RFPLL: {snapshot['rfpll_samples']} divider samples in "
        f"{snapshot['rfpll_batches']} batches, "
        f"{snapshot['rfpll_corrections']} pattern corrections; "
        f"ADC: {snapshot['adc_samples']} samples in "
        f"{snapshot['adc_batches']} batches; errors: {snapshot['errors']}"
    )
    if snapshot["last_error"]:
        print(f"last error: {snapshot['last_error']}", file=sys.stderr)
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args, qt_args = parser.parse_known_args(argv)

    try:
        config = _load(args)
    except ConfigError as exc:
        print(f"tasman-radar-sim: {exc}", file=sys.stderr)
        return 2

    if args.check:
        if args.json:
            json.dump({"waveform": _waveform_info(config),
                       "config": config.to_dict()},
                      sys.stdout, indent=2)
            sys.stdout.write("\n")
        else:
            _print_waveform_info(config)
        return 0

    if args.simulate:
        try:
            acquisition = simulate_acquisition(
                config,
                chirps=args.chirps,
                samples_per_chirp=args.samples,
                sample_rate_hz=args.sample_rate,
                quantize=not args.no_quantize,
            )
        except ValueError as exc:
            print(f"tasman-radar-sim: {exc}", file=sys.stderr)
            return 2
        if args.json:
            json.dump(_simulation_json(config, acquisition),
                      sys.stdout, indent=2)
            sys.stdout.write("\n")
        else:
            _print_waveform_info(config)
            print()
            print(acquisition.summary())
        return 0

    if args.headless:
        return _run_headless(config, args)

    # Import Qt only after all headless modes so --simulate/--check/--headless
    # work on hosts without a GUI toolkit or display.
    try:
        from .gui import MainWindow
        from .qtcompat import QApplication
    except ImportError as exc:
        print(f"tasman-radar-sim: {exc}", file=sys.stderr)
        return 2

    try:
        app = QApplication([sys.argv[0], *qt_args])
    except Exception as exc:  # pragma: no cover - platform plugin failure
        print(f"tasman-radar-sim: cannot create QApplication: {exc}",
              file=sys.stderr)
        return 2
    app.setOrganizationName("Tasman")
    app.setApplicationName("Tasman FMCW Radar Simulator")
    app.setApplicationVersion(__version__)
    app.setApplicationDisplayName("Tasman FMCW Radar Simulator")
    window = MainWindow(
        initial_config=config,
        rfpll_endpoint=args.rfpll_endpoint,
        adc_endpoint=args.adc_endpoint,
        auto_start=args.start,
    )
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
