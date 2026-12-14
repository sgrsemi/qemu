# SPDX-License-Identifier: GPL-2.0-or-later
"""Wire-protocol codec tests for TRFP/TRFA and TADC/TADR."""

from __future__ import annotations

import struct
import sys
import unittest
from pathlib import Path

TOOL_DIR = Path(__file__).resolve().parents[1]
if str(TOOL_DIR) not in sys.path:
    sys.path.insert(0, str(TOOL_DIR))

from tasman_radar_sim import adc_stream, rfpll_stream  # noqa: E402
from tasman_radar_sim.protocol import (  # noqa: E402
    EndpointError,
    ProtocolError,
    parse_endpoint,
)


class RFPLLCodecTests(unittest.TestCase):
    def test_request_roundtrip(self) -> None:
        samples = [(1000, 600 << 25), (1025, (600 << 25) + 10),
                   (1050, (601 << 25) - 5)]
        data = rfpll_stream.encode_request(7, samples)
        request = rfpll_stream.decode_request(data)
        self.assertEqual(request.sequence, 7)
        self.assertEqual(request.samples, tuple(samples))
        self.assertEqual(request.count, 3)

    def test_ack_roundtrip(self) -> None:
        ack = rfpll_stream.encode_ack(0xFFFFFFFF, 256)
        sequence, count = rfpll_stream.decode_ack(ack)
        self.assertEqual(sequence, 0xFFFFFFFF)
        self.assertEqual(count, 256)

    def test_request_rejects_bad_header(self) -> None:
        with self.assertRaises(ProtocolError):
            rfpll_stream.decode_request(b"TRFX" + bytes(12) +
                                        rfpll_stream.RECORD.pack(1, 2))
        with self.assertRaises(ProtocolError):
            rfpll_stream.decode_request(struct.pack("<4sIII", b"TRFP", 2, 1, 0)
                                        + rfpll_stream.RECORD.pack(1, 2))
        with self.assertRaises(ProtocolError):
            rfpll_stream.decode_request(struct.pack("<4sIII", b"TRFP", 1, 0, 0))
        with self.assertRaises(ProtocolError):
            rfpll_stream.decode_request(
                struct.pack("<4sIII", b"TRFP", 1,
                            rfpll_stream.MAX_BATCH + 1, 0)
            )

    def test_request_rejects_truncation_and_duplicate_time(self) -> None:
        data = rfpll_stream.encode_request(0, [(1000, 1), (1025, 2)])
        with self.assertRaises(ProtocolError):
            rfpll_stream.decode_request(data[:-1])
        duplicate = rfpll_stream.HEADER.pack(
            b"TRFP", 1, 2, 0
        ) + rfpll_stream.RECORD.pack(1000, 1) + rfpll_stream.RECORD.pack(1000, 2)
        with self.assertRaises(ProtocolError):
            rfpll_stream.decode_request(duplicate)

    def test_encode_request_limits(self) -> None:
        with self.assertRaises(ProtocolError):
            rfpll_stream.encode_request(0, [])
        with self.assertRaises(ProtocolError):
            rfpll_stream.encode_ack(0, 0)


class ADCCodecTests(unittest.TestCase):
    def test_request_roundtrip(self) -> None:
        timestamps = (1000, 1100, 1200, 1300)
        request = adc_stream.decode_request(
            adc_stream.encode_request(3, timestamps)
        )
        self.assertEqual(request.sequence, 3)
        self.assertEqual(request.timestamps_ns, timestamps)

    def test_reply_roundtrip_and_clamping(self) -> None:
        values = [0.4, -0.4, 123.6, adc_stream.INT32_MAX + 10,
                  adc_stream.INT32_MIN - 10]
        data = adc_stream.encode_reply(9, values)
        sequence, decoded = adc_stream.decode_reply(data)
        self.assertEqual(sequence, 9)
        self.assertEqual(decoded, (0, 0, 124, adc_stream.INT32_MAX,
                                   adc_stream.INT32_MIN))
        with self.assertRaises(ProtocolError):
            adc_stream.encode_reply(0, [float("nan")])

    def test_request_validation(self) -> None:
        with self.assertRaises(ProtocolError):
            adc_stream.decode_request(b"TADX" + bytes(12) + struct.pack("<Q", 1))
        with self.assertRaises(ProtocolError):
            adc_stream.decode_request(
                adc_stream.HEADER.pack(b"TADC", 1, 2, 0)
                + struct.pack("<QQ", 100, 100)
            )
        with self.assertRaises(ProtocolError):
            adc_stream.decode_request(
                adc_stream.HEADER.pack(b"TADC", 1, 1, 0)
                + struct.pack("<Q", 100) + b"\x00"
            )  # trailing data
        with self.assertRaises(ProtocolError):
            adc_stream.encode_request(0, [])
        with self.assertRaises(ProtocolError):
            adc_stream.encode_reply(0, [1] * (adc_stream.MAX_BATCH + 1))

    def test_reply_validation(self) -> None:
        with self.assertRaises(ProtocolError):
            adc_stream.decode_reply(b"TADX" + bytes(12) + struct.pack("<i", 1))
        with self.assertRaises(ProtocolError):
            adc_stream.decode_reply(adc_stream.REPLY.pack(b"TADR", 1, 2, 0)
                                    + struct.pack("<i", 1))


class EndpointTests(unittest.TestCase):
    def test_parse_tcp_and_unix(self) -> None:
        endpoint = parse_endpoint("tcp:127.0.0.1:5555")
        self.assertEqual((endpoint.kind, endpoint.host, endpoint.port),
                         ("tcp", "127.0.0.1", 5555))
        endpoint = parse_endpoint("tcp:[::1]:5555")
        self.assertEqual((endpoint.host, endpoint.port), ("::1", 5555))
        endpoint = parse_endpoint("/tmp/radar.sock")
        self.assertEqual((endpoint.kind, endpoint.path),
                         ("unix", "/tmp/radar.sock"))
        with self.assertRaises(EndpointError):
            parse_endpoint("")
        with self.assertRaises(EndpointError):
            parse_endpoint("tcp:localhost")
        with self.assertRaises(EndpointError):
            parse_endpoint("tcp:localhost:99999")


if __name__ == "__main__":
    unittest.main()
