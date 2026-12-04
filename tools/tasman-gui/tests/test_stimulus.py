# SPDX-License-Identifier: GPL-2.0-or-later
"""Tests for the ADC stimulus protocol, waveform and server."""

from __future__ import annotations

import os
import socket
import struct
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from pathlib import Path

TOOL_DIR = Path(__file__).resolve().parents[1]
if str(TOOL_DIR) not in sys.path:
    sys.path.insert(0, str(TOOL_DIR))

from tasman_gui.qemu import QemuProcess  # noqa: E402
from tasman_gui.stimulus import (  # noqa: E402
    ADCStimulusServer,
    HEADER,
    INT32_MAX,
    INT32_MIN,
    PROTOCOL_VERSION,
    StimulusError,
    StimulusProtocolError,
    Waveform,
    clamp_i32,
    decode_request,
    encode_reply,
)


def make_request(sequence: int, timestamps: list[int]) -> bytes:
    return HEADER.pack(
        b"TADC", PROTOCOL_VERSION, len(timestamps), sequence
    ) + struct.pack(f"<{len(timestamps)}Q", *timestamps)


def recv_exact(sock: socket.socket, size: int) -> bytes:
    data = bytearray()
    while len(data) < size:
        chunk = sock.recv(size - len(data))
        if not chunk:
            raise ConnectionError("socket closed")
        data += chunk
    return bytes(data)


def recv_reply(sock: socket.socket, count: int) -> tuple[int, int, int, list[int]]:
    data = recv_exact(sock, HEADER.size + count * 4)
    magic, version, got_count, sequence = HEADER.unpack_from(data, 0)
    if magic != b"TADR":
        raise AssertionError(f"bad reply magic {magic!r}")
    values = list(struct.unpack_from(f"<{got_count}i", data, HEADER.size))
    return version, got_count, sequence, values


def wait_until(predicate, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return predicate()


def write_adc_probe_elf(path: Path) -> Path:
    """Write a tiny RV32 ELF that samples ADC1 and prints DR as hex on UART0.

    It enables buffered continuous conversion, polls the data-valid bit, and
    prints the 12-bit sample value as four hexadecimal digits.  This gives the
    integration test an observable result from the stimulus server.
    """

    words = [
        0x400022B7,  # lui t0, 0x40002          ; UART0 base
        0x00100313,  # addi t1, zero, 1         ; UART clock setup
        0x0062A423,  # sw t1, 36(t0)
        0x430003B7,  # lui t2, 0x43000          ; ADC1 base
        0x00300E37,  # lui t3, 0x300
        0x60700E93,  # addi t4, zero, 0x607
        0x01DE6E33,  # or t3, t3, t4
        0x01C3A223,  # sw t3, 4(t2)             ; CR: EN|CONT|BUF
        0x00010FB7,  # lui t6, 0x10             ; DV mask
        0x00010FB7,  # lui t6, 0x10             ; reload mask after printing
        0x0083AF03,  # lw t5, 8(t2)
        0x01FF7EB3,  # and t4, t5, t6
        0xFE0E8AE3,  # beq t4, zero, poll
        0x00CF5E93,  # srli t4, t5, 12
        0x00FEFE93,  # andi t4, t4, 0xf
        0x034000EF,  # jal ra, print_nibble
        0x008F5E93,  # srli t4, t5, 8
        0x00FEFE93,  # andi t4, t4, 0xf
        0x028000EF,  # jal ra, print_nibble
        0x004F5E93,  # srli t4, t5, 4
        0x00FEFE93,  # andi t4, t4, 0xf
        0x01C000EF,  # jal ra, print_nibble
        0x000F5E93,  # srli t4, t5, 0
        0x00FEFE93,  # andi t4, t4, 0xf
        0x010000EF,  # jal ra, print_nibble
        0x00A00E93,  # addi t4, zero, 10        ; newline
        0x01D2A023,  # sw t4, 0(t0)
        0xFA000CE3,  # beq zero, zero, poll
        0x030E8F93,  # addi t6, t4, '0'
        0x00A00E13,  # addi t3, zero, 10
        0x01CEC463,  # blt t4, t3, store_nibble
        0x037E8F93,  # addi t6, t4, 'A' - 10
        0x01F2A023,  # sw t6, 0(t0)
        0x00008067,  # jalr zero, 0(ra)
    ]
    code = struct.pack(f"<{len(words)}I", *words)
    ident = b"\x7fELF\x01\x01\x01" + bytes(9)
    ehdr = struct.pack(
        "<16sHHIIIIIHHHHHH", ident, 2, 243, 1, 0x20000010,
        52, 0, 0, 52, 32, 1, 0, 0, 0,
    )
    phdr = struct.pack(
        "<IIIIIIII", 1, 0x100, 0x20000000, 0x20000000,
        16 + len(code), 16 + len(code), 5, 0x100,
    )
    path.write_bytes(
        ehdr + phdr + bytes(0x100 - len(ehdr) - len(phdr))
        + bytes(16) + code
    )
    return path


class WaveformTests(unittest.TestCase):
    def test_sine_values(self) -> None:
        wave = Waveform(
            shape="sine", frequency_hz=1000.0,
            amplitude_uv=600_000.0, offset_uv=600_000.0,
        )
        self.assertEqual(wave.voltage_at(0), 600_000)
        self.assertEqual(wave.voltage_at(250_000), 1_200_000)
        self.assertEqual(wave.voltage_at(500_000), 600_000)
        self.assertEqual(wave.voltage_at(750_000), 0)

    def test_phase_cycles(self) -> None:
        wave = Waveform(
            shape="sine", frequency_hz=1000.0,
            amplitude_uv=600_000.0, offset_uv=600_000.0,
            phase_cycles=0.25,
        )
        self.assertEqual(wave.voltage_at(0), 1_200_000)
        self.assertEqual(wave.voltage_at(250_000), 600_000)

    def test_square_values(self) -> None:
        wave = Waveform(
            shape="square", frequency_hz=1000.0,
            amplitude_uv=500_000.0, offset_uv=500_000.0,
        )
        self.assertEqual(wave.voltage_at(0), 1_000_000)
        self.assertEqual(wave.voltage_at(499_999), 1_000_000)
        self.assertEqual(wave.voltage_at(500_000), 0)

    def test_triangle_values(self) -> None:
        wave = Waveform(
            shape="triangle", frequency_hz=1000.0,
            amplitude_uv=600_000.0, offset_uv=600_000.0,
        )
        self.assertEqual(wave.voltage_at(0), 1_200_000)
        self.assertEqual(wave.voltage_at(250_000), 600_000)
        self.assertEqual(wave.voltage_at(500_000), 0)

    def test_sawtooth_values(self) -> None:
        wave = Waveform(
            shape="sawtooth", frequency_hz=1000.0,
            amplitude_uv=600_000.0, offset_uv=600_000.0,
        )
        self.assertEqual(wave.voltage_at(0), 0)
        self.assertEqual(wave.voltage_at(250_000), 300_000)
        self.assertEqual(wave.voltage_at(500_000), 600_000)

    def test_dc_values(self) -> None:
        wave = Waveform(
            shape="dc", frequency_hz=0.0,
            amplitude_uv=0.0, offset_uv=777_000.0,
        )
        for timestamp in (0, 1, 10**12):
            self.assertEqual(wave.voltage_at(timestamp), 777_000)

    def test_noise_is_deterministic(self) -> None:
        wave = Waveform(
            shape="dc", frequency_hz=0.0, amplitude_uv=0.0,
            offset_uv=0.0, noise_uv=10_000.0, seed=1234,
        )
        first = wave.voltage_at(123456789)
        second = wave.voltage_at(123456789)
        self.assertEqual(first, second)
        self.assertGreaterEqual(first, -10_000)
        self.assertLessEqual(first, 10_000)
        values = {wave.voltage_at(t) for t in range(0, 1000, 7)}
        self.assertGreater(len(values), 1)

    def test_noise_seed_changes_values(self) -> None:
        kwargs = dict(
            shape="dc", frequency_hz=0.0, amplitude_uv=0.0,
            offset_uv=0.0, noise_uv=1000.0,
        )
        one = Waveform(seed=1, **kwargs).voltage_at(42)
        two = Waveform(seed=2, **kwargs).voltage_at(42)
        self.assertNotEqual(one, two)

    def test_clamping(self) -> None:
        self.assertEqual(clamp_i32(2**40), INT32_MAX)
        self.assertEqual(clamp_i32(-(2**40)), INT32_MIN)
        wave = Waveform(
            shape="dc", frequency_hz=0.0, amplitude_uv=0.0,
            offset_uv=3_000_000_000.0,
        )
        self.assertEqual(wave.voltage_at(0), INT32_MAX)

    def test_validation(self) -> None:
        with self.assertRaises(ValueError):
            Waveform(shape="bogus")
        with self.assertRaises(ValueError):
            Waveform(frequency_hz=-1)
        with self.assertRaises(ValueError):
            Waveform(amplitude_uv=-1)
        with self.assertRaises(ValueError):
            Waveform(noise_uv=-1)
        with self.assertRaises(ValueError):
            Waveform(offset_uv=float("inf"))
        with self.assertRaises(ValueError):
            Waveform(seed=1.5)

    def test_dc_ignores_frequency(self) -> None:
        wave = Waveform(
            shape="dc", frequency_hz=1_000_000.0,
            amplitude_uv=0.0, offset_uv=123_000.0,
        )
        self.assertEqual(wave.voltage_at(9), 123_000)


class ProtocolTests(unittest.TestCase):
    def test_decode_valid(self) -> None:
        request = decode_request(make_request(7, [100, 200, 300]))
        self.assertEqual(request.sequence, 7)
        self.assertEqual(request.timestamps_ns, (100, 200, 300))
        self.assertEqual(request.count, 3)

    def test_decode_bad_magic(self) -> None:
        data = HEADER.pack(b"XXXX", 1, 1, 0) + struct.pack("<Q", 1)
        with self.assertRaises(StimulusProtocolError):
            decode_request(data)

    def test_decode_bad_version(self) -> None:
        data = HEADER.pack(b"TADC", 2, 1, 0) + struct.pack("<Q", 1)
        with self.assertRaises(StimulusProtocolError):
            decode_request(data)

    def test_decode_bad_count(self) -> None:
        for count in (0, 65):
            data = HEADER.pack(b"TADC", 1, count, 0)
            with self.assertRaises(StimulusProtocolError):
                decode_request(data)

    def test_decode_short(self) -> None:
        with self.assertRaises(StimulusProtocolError):
            decode_request(b"TADC")
        data = HEADER.pack(b"TADC", 1, 2, 0) + struct.pack("<Q", 1)
        with self.assertRaises(StimulusProtocolError):
            decode_request(data)

    def test_decode_extra_bytes(self) -> None:
        data = make_request(0, [1]) + b"x"
        with self.assertRaises(StimulusProtocolError):
            decode_request(data)

    def test_encode_reply(self) -> None:
        reply = encode_reply(9, [-1, 0, 600_000, 1_200_000])
        magic, version, count, sequence = HEADER.unpack_from(reply, 0)
        self.assertEqual(magic, b"TADR")
        self.assertEqual(version, 1)
        self.assertEqual(count, 4)
        self.assertEqual(sequence, 9)
        self.assertEqual(
            struct.unpack_from("<4i", reply, HEADER.size),
            (-1, 0, 600_000, 1_200_000),
        )

    def test_encode_reply_clamps(self) -> None:
        reply = encode_reply(0, [2**40, -(2**40)])
        values = struct.unpack_from("<2i", reply, HEADER.size)
        self.assertEqual(values, (INT32_MAX, INT32_MIN))

    def test_encode_reply_sequence_wraps(self) -> None:
        reply = encode_reply(2**32 + 5, [0])
        _, _, _, sequence = HEADER.unpack_from(reply, 0)
        self.assertEqual(sequence, 5)

    def test_encode_reply_count_validation(self) -> None:
        with self.assertRaises(StimulusProtocolError):
            encode_reply(0, [])
        with self.assertRaises(StimulusProtocolError):
            encode_reply(0, [0] * 65)


class ServerTests(unittest.TestCase):
    def setUp(self) -> None:
        self._servers: list[ADCStimulusServer] = []

    def tearDown(self) -> None:
        for server in self._servers:
            server.stop()
        self._servers.clear()

    def start(self, waveform: Waveform, **kwargs) -> ADCStimulusServer:
        server = ADCStimulusServer(waveform, **kwargs)
        server.start()
        self._servers.append(server)
        return server

    @staticmethod
    def connect(endpoint: str) -> socket.socket:
        host, port = endpoint[4:].rsplit(":", 1)
        sock = socket.create_connection((host, int(port)), timeout=3)
        sock.settimeout(3)
        return sock

    def test_serves_dc_samples(self) -> None:
        server = self.start(
            Waveform(
                shape="dc", frequency_hz=0.0, amplitude_uv=0.0,
                offset_uv=321_000.0,
            )
        )
        self.assertIsNotNone(server.endpoint)
        assert server.endpoint is not None
        self.assertTrue(server.endpoint.startswith("tcp:127.0.0.1:"))

        with self.connect(server.endpoint) as sock:
            sock.sendall(make_request(0, [10, 20, 30, 40]))
            version, count, sequence, values = recv_reply(sock, 4)
            self.assertEqual((version, count, sequence), (1, 4, 0))
            self.assertEqual(values, [321_000] * 4)

            sock.sendall(make_request(1, [50, 60]))
            version, count, sequence, values = recv_reply(sock, 2)
            self.assertEqual((version, count, sequence), (1, 2, 1))
            self.assertEqual(values, [321_000] * 2)

        self.assertTrue(
            wait_until(lambda: not server.stats.connected), "still connected"
        )
        stats = server.stats
        self.assertEqual(stats.batches, 2)
        self.assertEqual(stats.samples, 6)
        self.assertEqual(stats.last_sequence, 1)

    def test_serves_waveform(self) -> None:
        server = self.start(
            Waveform(
                shape="sine", frequency_hz=1000.0,
                amplitude_uv=600_000.0, offset_uv=600_000.0,
            )
        )
        assert server.endpoint is not None
        with self.connect(server.endpoint) as sock:
            sock.sendall(make_request(0, [0, 250_000, 500_000, 750_000]))
            _, _, _, values = recv_reply(sock, 4)
            self.assertEqual(values, [600_000, 1_200_000, 600_000, 0])

    def test_malformed_request_then_reconnect(self) -> None:
        server = self.start(
            Waveform(
                shape="dc", frequency_hz=0.0, amplitude_uv=0.0,
                offset_uv=42_000.0,
            )
        )
        assert server.endpoint is not None
        with self.connect(server.endpoint) as sock:
            sock.sendall(HEADER.pack(b"NOPE", 1, 1, 0) + struct.pack("<Q", 1))
            try:
                closed = sock.recv(1) == b""
            except ConnectionResetError:
                closed = True
            self.assertTrue(closed)
        self.assertTrue(
            wait_until(lambda: "magic" in server.stats.last_error),
            server.stats.last_error,
        )
        with self.connect(server.endpoint) as sock:
            sock.sendall(make_request(0, [1]))
            _, _, _, values = recv_reply(sock, 1)
            self.assertEqual(values, [42_000])

    def test_stop_while_connected(self) -> None:
        server = self.start(
            Waveform(
                shape="dc", frequency_hz=0.0, amplitude_uv=0.0,
                offset_uv=1000.0,
            )
        )
        assert server.endpoint is not None
        sock = self.connect(server.endpoint)
        try:
            sock.sendall(make_request(0, [1]))
            recv_reply(sock, 1)
            server.stop()
            self._servers.remove(server)
            self.assertFalse(server.is_running)
            sock.settimeout(2)
            self.assertEqual(sock.recv(1), b"")
        finally:
            sock.close()

    def test_start_twice_raises(self) -> None:
        server = self.start(
            Waveform(
                shape="dc", frequency_hz=0.0, amplitude_uv=0.0,
                offset_uv=0.0,
            )
        )
        with self.assertRaises(StimulusError):
            server.start()

    @unittest.skipUnless(hasattr(socket, "AF_UNIX"), "Unix sockets unavailable")
    def test_unix_socket(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / "stimulus.sock")
            server = self.start(
                Waveform(
                    shape="dc", frequency_hz=0.0, amplitude_uv=0.0,
                    offset_uv=555_000.0,
                ),
                unix_path=path,
            )
            self.assertEqual(server.endpoint, path)
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.settimeout(3)
            try:
                sock.connect(path)
                sock.sendall(make_request(0, [1, 2]))
                _, _, _, values = recv_reply(sock, 2)
                self.assertEqual(values, [555_000, 555_000])
            finally:
                sock.close()
            server.stop()
            self._servers.remove(server)
            self.assertFalse(os.path.exists(path))

    def test_events(self) -> None:
        events: list[tuple[str, dict]] = []
        server = self.start(
            Waveform(
                shape="dc", frequency_hz=0.0, amplitude_uv=0.0,
                offset_uv=0.0,
            ),
            on_event=lambda event, payload: events.append((event, payload)),
        )
        assert server.endpoint is not None
        with self.connect(server.endpoint) as sock:
            sock.sendall(make_request(0, [1]))
            recv_reply(sock, 1)
        self.assertTrue(
            wait_until(
                lambda: any(event == "disconnected" for event, _ in events)
            )
        )
        names = [event for event, _ in events]
        self.assertIn("listening", names)
        self.assertIn("connected", names)


class IntegrationTests(unittest.TestCase):
    def test_fake_qemu_fetches_samples(self) -> None:
        waveform = Waveform(
            shape="sine", frequency_hz=1000.0,
            amplitude_uv=600_000.0, offset_uv=600_000.0,
        )
        server = ADCStimulusServer(waveform)
        server.start()
        self.addCleanup(server.stop)
        assert server.endpoint is not None

        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "fake_qemu_adc.py"
            script.write_text(
                textwrap.dedent(
                    """
                    import socket, struct, sys

                    endpoint = None
                    for argument in sys.argv:
                        if argument.startswith("tasman-adc.stimulus="):
                            endpoint = argument.split("=", 1)[1]
                    if endpoint is None:
                        raise SystemExit("no stimulus endpoint")

                    host, port = endpoint[4:].rsplit(":", 1)
                    sock = socket.create_connection((host, int(port)))
                    request = (struct.pack("<4sIII", b"TADC", 1, 2, 0)
                               + struct.pack("<QQ", 0, 250000))
                    sock.sendall(request)
                    data = b""
                    while len(data) < 24:
                        chunk = sock.recv(24 - len(data))
                        if not chunk:
                            raise SystemExit("short reply")
                        data += chunk
                    magic, version, count, sequence, one, two = (
                        struct.unpack("<4sIIIii", data)
                    )
                    print(f"magic={magic.decode()} values={one},{two}")
                    sock.close()
                    """
                )
            )
            output: list[str] = []
            exited = threading.Event()
            process = QemuProcess(
                [
                    sys.executable,
                    str(script),
                    "-global",
                    f"tasman-adc.stimulus={server.endpoint}",
                ],
                on_stdout=output.append,
                on_exited=lambda _code: exited.set(),
            )
            process.start()
            self.assertTrue(exited.wait(5), "fake QEMU did not exit")
            self.assertIn("values=600000,1200000", "".join(output))

    @unittest.skipUnless(
        sys.platform.startswith("linux"),
        "real QEMU ADC test is Linux-only in this tree",
    )
    def test_real_qemu_requests_adc_samples(self) -> None:
        from tasman_gui.qemu import find_default_qemu

        executable = find_default_qemu()
        if not executable:
            self.skipTest("qemu-system-riscv32 not available")
        if not os.access(executable, os.X_OK):
            self.skipTest("qemu-system-riscv32 not executable")
        try:
            machines = subprocess.run(
                [executable, "-M", "help"],
                capture_output=True,
                text=True,
                timeout=10,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            self.skipTest(f"cannot probe QEMU: {exc}")
        if "tasman_emu" not in machines.stdout:
            self.skipTest("QEMU build does not include tasman_emu")

        server = ADCStimulusServer(
            Waveform(
                shape="dc", frequency_hz=0.0, amplitude_uv=0.0,
                offset_uv=600_000.0,
            )
        )
        endpoint = server.start()
        self.addCleanup(server.stop)
        with tempfile.TemporaryDirectory() as tmp:
            elf = write_adc_probe_elf(Path(tmp) / "adc_probe.elf")
            output: list[str] = []
            errors: list[str] = []
            got_sample = threading.Event()

            def on_stdout(text: str) -> None:
                output.append(text)
                if "0800" in "".join(output):
                    got_sample.set()

            process = QemuProcess(
                [
                    executable,
                    "-M",
                    "tasman_emu",
                    "-display",
                    "none",
                    "-monitor",
                    "none",
                    "-serial",
                    "stdio",
                    "-icount",
                    "shift=5,align=off,sleep=off",
                    "-global",
                    f"tasman-adc.stimulus={endpoint}",
                    "-kernel",
                    str(elf),
                ],
                on_stdout=on_stdout,
                on_stderr=errors.append,
            )
            process.start()
            try:
                self.assertTrue(
                    got_sample.wait(10.0),
                    "guest did not print an ADC sample; stderr: "
                    + "".join(errors),
                )
                self.assertIn("0800", "".join(output))
                stats = server.stats
                self.assertTrue(stats.connected)
                self.assertGreaterEqual(stats.samples, 64)
                self.assertEqual(stats.last_error, "")
            finally:
                process.stop(timeout=3.0)


if __name__ == "__main__":
    unittest.main()
