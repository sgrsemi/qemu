# SPDX-License-Identifier: GPL-2.0-or-later
"""Optional end-to-end test against a real QEMU Tasman build.

The tiny RV32 program below programs the RFPLL for a 24 GHz / 100 MHz
sawtooth and enables ADC1 in continuous 10 MHz mode.  QEMU then connects to
the simulator exactly as it would for a real firmware run.  The test is
skipped when no qemu-system-riscv32 build can be found; set TASMAN_QEMU to
point at one explicitly.
"""

from __future__ import annotations

import os
import struct
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

TOOL_DIR = Path(__file__).resolve().parents[1]
if str(TOOL_DIR) not in sys.path:
    sys.path.insert(0, str(TOOL_DIR))

from tasman_radar_sim.config import default_config  # noqa: E402
from tasman_radar_sim.server import RadarStreamServer  # noqa: E402


def find_qemu() -> Path | None:
    candidates: list[Path] = []
    if os.environ.get("TASMAN_QEMU"):
        candidates.append(Path(os.environ["TASMAN_QEMU"]))
    qemu_root = TOOL_DIR.parent.parent
    candidates.extend([
        qemu_root / "build-linux" / "qemu-system-riscv32",
        qemu_root / "build" / "qemu-system-riscv32",
        qemu_root / "build1" / "qemu-system-riscv32",
    ])
    for candidate in candidates:
        if candidate.is_file() and os.access(candidate, os.X_OK):
            return candidate
    return None


QEMU = find_qemu()


def _lui(rd: int, imm20: int) -> int:
    return ((imm20 & 0xFFFFF) << 12) | (rd << 7) | 0x37


def _addi(rd: int, rs1: int, imm: int) -> int:
    return ((imm & 0xFFF) << 20) | (rs1 << 15) | (rd << 7) | 0x13


def _sw(rs2: int, rs1: int, imm: int) -> int:
    return (
        (((imm >> 5) & 0x7F) << 25)
        | (rs2 << 20)
        | (rs1 << 15)
        | (2 << 12)
        | ((imm & 0x1F) << 7)
        | 0x23
    )


def _li(rd: int, value: int) -> list[int]:
    value &= 0xFFFFFFFF
    signed = value - (1 << 32) if value >= (1 << 31) else value
    if -2048 <= signed <= 2047:
        return [_addi(rd, 0, signed)]
    high = (signed + 0x800) >> 12
    low = signed - (high << 12)
    instructions = [_lui(rd, high & 0xFFFFF)]
    if low:
        instructions.append(_addi(rd, rd, low))
    return instructions


def make_probe_elf() -> bytes:
    code: list[int] = []
    # RFPLL: NIR=600, NFR=0, DOR=327680, SOR=256, RCR=0, then
    # CR = RAMP_ON | MMD_EN | CP_EN | PFD_EN (0x000c0880).
    code += _li(5, 0x40005000)
    code += _li(6, 600) + [_sw(6, 5, 0x0C)]
    code += [_sw(0, 5, 0x08)]
    code += _li(6, 327680) + [_sw(6, 5, 0x20)]
    code += _li(6, 256) + [_sw(6, 5, 0x24)]
    code += [_sw(0, 5, 0x10)]
    code += _li(6, 0x000C0880) + [_sw(6, 5, 0x04)]
    # ADC1: EN | CONT | SMP=10 MHz mode, no buffered FIFO.
    code += _li(7, 0x43000000)
    code += _li(6, 0x303) + [_sw(6, 7, 0x04)]
    code += [0x0000006F]  # jal x0, 0
    raw = struct.pack(f"<{len(code)}I", *code)
    ident = b"\x7fELF\x01\x01\x01" + bytes(9)
    header = struct.pack(
        "<16sHHIIIIIHHHHHH", ident, 2, 243, 1, 0x20000010,
        52, 0, 0, 52, 32, 1, 0, 0, 0,
    )
    program = struct.pack(
        "<IIIIIIII", 1, 0x100, 0x20000000, 0x20000000,
        16 + len(raw), 16 + len(raw), 5, 0x100,
    )
    return (
        header + program
        + bytes(0x100 - len(header) - len(program))
        + bytes(16) + raw
    )


@unittest.skipUnless(QEMU is not None, "no qemu-system-riscv32 build found")
class QemuIntegrationTests(unittest.TestCase):
    def test_real_qemu_drives_both_sockets(self) -> None:
        assert QEMU is not None
        config = default_config()
        server = RadarStreamServer(
            config,
            rfpll_endpoint="tcp:127.0.0.1:0",
            adc_endpoint="tcp:127.0.0.1:0",
        )
        server.start()
        process: subprocess.Popen[str] | None = None
        try:
            with tempfile.TemporaryDirectory() as directory:
                image = Path(directory) / "radar_probe.elf"
                image.write_bytes(make_probe_elf())
                command = [
                    str(QEMU),
                    "-M", "tasman_emu",
                    "-display", "none",
                    "-serial", "none",
                    "-kernel", str(image),
                    "-icount", "shift=5,align=off,sleep=off",
                    "-global", f"tasman-rfpll.model={server.rfpll_endpoint}",
                    "-global",
                    f"tasman-rfpll.batch-size={config.waveform.pll_batch_size}",
                    "-global", f"tasman-adc.stimulus={server.adc_endpoint}",
                ]
                process = subprocess.Popen(
                    command, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    text=True,
                )
                deadline = time.monotonic() + 20.0
                snapshot: dict[str, object] = {}
                while time.monotonic() < deadline:
                    snapshot = server.stats_snapshot()
                    if (snapshot["rfpll_samples"] > 0
                            and snapshot["adc_samples"] > 0):
                        break
                    if process.poll() is not None:
                        break
                    time.sleep(0.05)
                stdout, stderr = "", ""
                if process.poll() is not None:
                    stdout, stderr = process.communicate()
                snapshot = server.stats_snapshot()
                self.assertGreater(
                    snapshot["rfpll_samples"], 0,
                    f"QEMU produced no RFPLL samples: {stderr}",
                )
                self.assertGreater(
                    snapshot["adc_samples"], 0,
                    f"QEMU produced no ADC requests: {stderr}",
                )
                self.assertEqual(snapshot["rfpll_corrections"], 0)
                self.assertEqual(snapshot["errors"], 0,
                                 snapshot["last_error"])
                self.assertTrue(snapshot["adc_last_rf_on"])
                self.assertGreater(snapshot["adc_last_max_if_uv"], 1000.0)
                self.assertEqual(snapshot["adc_last_clipped"], 0)
        finally:
            if process is not None and process.poll() is None:
                process.terminate()
                try:
                    process.communicate(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.communicate()
            server.stop()


if __name__ == "__main__":
    unittest.main()
