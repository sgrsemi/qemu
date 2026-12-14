# SPDX-License-Identifier: GPL-2.0-or-later
"""Socket-server tests using the same wire protocols as QEMU."""

from __future__ import annotations

import socket
import struct
import sys
import tempfile
import time
import unittest
from pathlib import Path

TOOL_DIR = Path(__file__).resolve().parents[1]
if str(TOOL_DIR) not in sys.path:
    sys.path.insert(0, str(TOOL_DIR))

from tasman_radar_sim import adc_stream, rfpll_stream  # noqa: E402
from tasman_radar_sim.config import default_config  # noqa: E402
from tasman_radar_sim.protocol import ProtocolError  # noqa: E402
from tasman_radar_sim.rf_model import generate_plan_samples  # noqa: E402
from tasman_radar_sim.server import (  # noqa: E402
    RadarAmbience,
    RadarStreamServer,
)


def recv_exact(sock: socket.socket, size: int) -> bytes:
    data = bytearray()
    while len(data) < size:
        part = sock.recv(size - len(data))
        if not part:
            raise ConnectionError("socket closed")
        data += part
    return bytes(data)


def connect_tcp(endpoint: str) -> socket.socket:
    host_port = endpoint[4:]
    host, _, port = host_port.rpartition(":")
    return socket.create_connection((host.strip("[]") or "127.0.0.1",
                                     int(port)), timeout=5)


def send_rfpll(sock: socket.socket, sequence: int, samples) -> None:
    sock.sendall(rfpll_stream.encode_request(sequence, samples))
    sequence_reply, count = rfpll_stream.decode_ack(
        recv_exact(sock, rfpll_stream.REPLY.size)
    )
    if sequence_reply != sequence or count != len(samples):
        raise AssertionError("bad RFPLL ack")


def send_adc(sock: socket.socket, sequence: int,
             timestamps) -> tuple[int, tuple[int, ...]]:
    sock.sendall(adc_stream.encode_request(sequence, timestamps))
    header = recv_exact(sock, adc_stream.REPLY.size)
    magic, version, count, _ = adc_stream.REPLY.unpack(header)
    if magic != adc_stream.REPLY_MAGIC or version != adc_stream.VERSION:
        raise AssertionError("bad ADC reply header")
    body = recv_exact(sock, count * adc_stream.I32.size)
    return adc_stream.decode_reply(header + body)


def wait_until(predicate, timeout: float = 3.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


class ServerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.config = default_config()
        self.waveform = self.config.waveform
        self.plan = self.waveform.plan()
        self.server = RadarStreamServer(
            self.config,
            rfpll_endpoint="tcp:127.0.0.1:0",
            adc_endpoint="tcp:127.0.0.1:0",
        )
        self.server.start()
        self.sockets: list[socket.socket] = []

    def tearDown(self) -> None:
        for sock in self.sockets:
            try:
                sock.close()
            except OSError:
                pass
        self.server.stop()

    def _connect(self, kind: str) -> socket.socket:
        endpoint = (self.server.rfpll_endpoint if kind == "rfpll"
                    else self.server.adc_endpoint)
        sock = connect_tcp(endpoint)
        self.sockets.append(sock)
        return sock

    def test_protocol_roundtrip_and_prediction(self) -> None:
        rfpll = self._connect("rfpll")
        start_ns = 1000
        first = list(generate_plan_samples(
            self.plan, 300, start_time_ns=start_ns
        ))
        send_rfpll(rfpll, 0, first)

        adc = self._connect("adc")
        last_t = first[-1][0]
        timestamps = tuple(last_t + index * 100 for index in range(64))
        sequence, values = send_adc(adc, 0, timestamps)
        self.assertEqual(sequence, 0)
        self.assertEqual(len(values), 64)

        # Compare against an independently driven model in the same state.
        expected_ambience = RadarAmbience(self.config)
        expected_ambience.ingest_rfpll(first)
        expected = expected_ambience.adc_voltages(timestamps)
        expected_values = tuple(
            max(adc_stream.INT32_MIN,
                min(adc_stream.INT32_MAX, int(round(value))))
            for value in expected["values_uv"]
        )
        self.assertEqual(values, expected_values)
        self.assertTrue(any(abs(value - 600_000) > 1000 for value in values))

        snapshot = self.server.stats_snapshot()
        self.assertTrue(snapshot["rfpll_connected"])
        self.assertTrue(snapshot["adc_connected"])
        self.assertEqual(snapshot["rfpll_samples"], 300)
        self.assertEqual(snapshot["adc_samples"], 64)
        self.assertEqual(snapshot["rfpll_corrections"], 0)
        self.assertTrue(snapshot["adc_last_rf_on"])
        self.assertEqual(snapshot["adc_predicted_samples"], 63)
        self.assertEqual(snapshot["errors"], 0)

        # The next authoritative batch contains the timestamps that were just
        # predicted; a correct plan means no pattern corrections.
        second = list(generate_plan_samples(
            self.plan, 100, start_time_ns=start_ns, start_index=300
        ))
        send_rfpll(rfpll, 1, second)
        snapshot = self.server.stats_snapshot()
        self.assertEqual(snapshot["rfpll_samples"], 400)
        self.assertEqual(snapshot["rfpll_corrections"], 0)
        self.assertEqual(snapshot["adc_predicted_samples"], 63)

        new_last = second[-1][0]
        sequence, values2 = send_adc(
            adc, 1, tuple(new_last + index * 100 for index in range(64))
        )
        self.assertEqual(sequence, 1)
        self.assertEqual(len(values2), 64)
        snapshot = self.server.stats_snapshot()
        self.assertEqual(snapshot["adc_batches"], 2)
        self.assertEqual(snapshot["adc_predicted_samples"], 63 + 63)
        self.assertEqual(snapshot["errors"], 0)

    def test_adc_before_pll_has_no_if(self) -> None:
        adc = self._connect("adc")
        timestamps = tuple(1000 + index * 100 for index in range(16))
        sequence, values = send_adc(adc, 0, timestamps)
        self.assertEqual(sequence, 0)
        expected_ambience = RadarAmbience(self.config)
        expected = expected_ambience.adc_voltages(timestamps)
        expected_values = tuple(
            max(adc_stream.INT32_MIN,
                min(adc_stream.INT32_MAX, int(round(value))))
            for value in expected["values_uv"]
        )
        self.assertEqual(values, expected_values)
        snapshot = self.server.stats_snapshot()
        self.assertFalse(snapshot["adc_last_rf_on"])
        self.assertEqual(snapshot["adc_inactive_batches"], 1)
        self.assertEqual(snapshot["adc_predicted_samples"], 0)
        self.assertEqual(snapshot["rfpll_samples"], 0)

    def test_auto_learning_prediction_over_socket(self) -> None:
        config = self.config.replace(
            waveform=self.waveform.replace(use_plan_for_prediction=False)
        )
        server = RadarStreamServer(
            config, rfpll_endpoint="tcp:127.0.0.1:0",
            adc_endpoint="tcp:127.0.0.1:0",
        )
        server.start()
        try:
            rfpll = connect_tcp(server.rfpll_endpoint)
            adc = connect_tcp(server.adc_endpoint)
            self.sockets.extend([rfpll, adc])
            samples = list(generate_plan_samples(
                self.plan, 300, start_time_ns=1000
            ))
            send_rfpll(rfpll, 0, samples)
            snapshot = server.stats_snapshot()
            self.assertEqual(snapshot["rfpll_corrections"], 1)
            timestamps = tuple(samples[-1][0] + 100 * index
                               for index in range(64))
            _sequence, values = send_adc(adc, 0, timestamps)
            expected_ambience = RadarAmbience(config)
            expected_ambience.ingest_rfpll(samples)
            expected = expected_ambience.adc_voltages(timestamps)
            expected_values = tuple(
                max(adc_stream.INT32_MIN,
                    min(adc_stream.INT32_MAX, int(round(value))))
                for value in expected["values_uv"]
            )
            self.assertEqual(values, expected_values)
            server_snapshot = server.stats_snapshot()
            self.assertEqual(server_snapshot["errors"], 0)
        finally:
            server.stop()

    def test_new_rfpll_connection_resets_rf_session(self) -> None:
        rfpll = self._connect("rfpll")
        send_rfpll(rfpll, 0, list(generate_plan_samples(
            self.plan, 100, start_time_ns=1000
        )))
        rfpll.close()
        self.sockets.remove(rfpll)
        self.assertTrue(wait_until(
            lambda: not self.server.stats_snapshot()["rfpll_connected"]
        ))

        second = self._connect("rfpll")
        new_start = 5000
        send_rfpll(second, 0, list(generate_plan_samples(
            self.plan, 50, start_time_ns=new_start
        )))
        self.assertEqual(self.server.ambience.rf.samples, 50)
        self.assertEqual(self.server.ambience.rf.last_t_ns,
                         new_start + 49 * 25)
        snapshot = self.server.stats_snapshot()
        self.assertEqual(snapshot["rfpll_samples"], 150)
        self.assertEqual(snapshot["errors"], 0)

    def test_malformed_request_reports_error_and_server_survives(self) -> None:
        sock = self._connect("rfpll")
        sock.sendall(b"TRFX" + bytes(12))
        self.assertTrue(wait_until(
            lambda: self.server.stats_snapshot()["errors"] >= 1
        ))
        snapshot = self.server.stats_snapshot()
        self.assertIn("magic", snapshot["last_error"])
        rfpll = self._connect("rfpll")
        send_rfpll(rfpll, 0, list(generate_plan_samples(
            self.plan, 10, start_time_ns=1000
        )))
        self.assertEqual(self.server.stats_snapshot()["rfpll_samples"], 10)

    def test_unix_endpoints_are_cleaned_up(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            rfpll_path = root / "rfpll.sock"
            adc_path = root / "adc.sock"
            server = RadarStreamServer(
                self.config,
                rfpll_endpoint=str(rfpll_path),
                adc_endpoint=str(adc_path),
            )
            server.start()
            try:
                self.assertTrue(rfpll_path.exists())
                self.assertTrue(adc_path.exists())
                sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
                sock.settimeout(5)
                sock.connect(str(rfpll_path))
                try:
                    send_rfpll(sock, 0, list(generate_plan_samples(
                        self.plan, 10, start_time_ns=1000
                    )))
                    snapshot = server.stats_snapshot()
                    self.assertEqual(snapshot["rfpll_samples"], 10)
                finally:
                    sock.close()
            finally:
                server.stop()
            self.assertFalse(rfpll_path.exists())
            self.assertFalse(adc_path.exists())

    def test_qemu_arguments_point_at_bound_endpoints(self) -> None:
        arguments = self.server.qemu_arguments()
        self.assertIn(
            f"tasman-rfpll.model={self.server.rfpll_endpoint}", arguments
        )
        self.assertIn(
            f"tasman-adc.stimulus={self.server.adc_endpoint}", arguments
        )
        self.assertIn(
            f"tasman-rfpll.batch-size={self.waveform.pll_batch_size}",
            arguments,
        )
        self.assertEqual(len(arguments), 6)


if __name__ == "__main__":
    unittest.main()
