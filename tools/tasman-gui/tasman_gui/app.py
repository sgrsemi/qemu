# SPDX-License-Identifier: GPL-2.0-or-later
"""Command-line entry point for the Tasman GUI."""

from __future__ import annotations

import argparse
import sys
from typing import Sequence

from . import __version__


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="tasman-gui",
        description=(
            "Qt frontend for the Tasman qemu-system-riscv32 machine. "
            "Unknown options are passed to Qt (for example -platform offscreen)."
        ),
    )
    parser.add_argument("--qemu", metavar="PATH", help="QEMU executable")
    parser.add_argument(
        "--machine", metavar="NAME", default=None, help="QEMU machine (-M)"
    )
    parser.add_argument("--kernel", metavar="ELF", help="ELF image to run")
    parser.add_argument(
        "--semihosting",
        action="store_true",
        default=None,
        help="enable RISC-V semihosting",
    )
    parser.add_argument(
        "--adc-mode",
        choices=("off", "internal", "external"),
        default=None,
        help="ADC stimulus mode",
    )
    parser.add_argument(
        "--adc-endpoint",
        metavar="ENDPOINT",
        default=None,
        help="external ADC endpoint, e.g. tcp:127.0.0.1:5555",
    )
    parser.add_argument(
        "--extra-args",
        metavar="ARGS",
        default=None,
        help="additional QEMU arguments (shell quoting supported)",
    )
    parser.add_argument(
        "--icount",
        action="store_true",
        default=None,
        help="use deterministic virtual time (-icount shift=5,...)",
    )
    parser.add_argument(
        "--version", action="version", version=f"%(prog)s {__version__}"
    )
    parser.add_argument(
        "--check-qemu",
        action="store_true",
        help="print the detected qemu-system-riscv32 path and exit",
    )
    parser.add_argument(
        "--check-bundled-qemu",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--startup-check",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    return parser


def _write(stream, message: str) -> None:
    """Write diagnostics when PyInstaller --windowed leaves stdio as None."""

    if stream is not None:
        print(message, file=stream)


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args, qt_args = parser.parse_known_args(argv)

    if args.check_bundled_qemu:
        from .qemu import find_bundled_qemu

        path = find_bundled_qemu()
        if path:
            _write(sys.stdout, path)
            return 0
        _write(sys.stderr, "tasman-gui: no bundled qemu-system-riscv32 found")
        return 1

    if args.check_qemu:
        from .qemu import find_default_qemu

        path = find_default_qemu()
        if path:
            _write(sys.stdout, path)
            return 0
        _write(sys.stderr, "tasman-gui: no qemu-system-riscv32 found")
        return 1

    # Import Qt only after argument parsing so --help, --version and the
    # --check-* diagnostics work on a host without a display or Qt binding.
    try:
        from .main_window import MainWindow
        from .qtcompat import QApplication
    except ImportError as exc:
        _write(sys.stderr, f"tasman-gui: {exc}")
        return 2

    try:
        app = QApplication([sys.argv[0], *qt_args])
    except Exception as exc:  # pragma: no cover - platform plugin failure
        _write(sys.stderr, f"tasman-gui: cannot create QApplication: {exc}")
        return 2
    app.setOrganizationName("Tasman")
    app.setApplicationName("Tasman Emulator GUI")
    app.setApplicationVersion(__version__)
    app.setApplicationDisplayName("Tasman Emulator GUI")

    initial: dict[str, object] = {}
    for name in (
        "qemu",
        "machine",
        "kernel",
        "semihosting",
        "adc_mode",
        "adc_endpoint",
        "extra_args",
        "icount",
    ):
        value = getattr(args, name)
        if value is not None:
            initial[name] = value
    if "icount" in initial:
        initial["deterministic_timing"] = initial.pop("icount")

    try:
        window = MainWindow(initial=initial)
    except Exception as exc:  # pragma: no cover - startup diagnostics
        _write(sys.stderr, f"tasman-gui: cannot create main window: {exc}")
        return 2
    if args.startup_check:
        window.close()
        return 0
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())
