# SPDX-License-Identifier: GPL-2.0-or-later
"""Wire protocol of QEMU's ``tasman-rfpll`` external model socket.

Version 1, all integers little-endian::

    request: "TRFP", u32 version, u32 count (1..1024), u32 sequence,
             count * { u64 timestamp_ns, i64 divider_q25 }
    reply:   "TRFA", u32 version, u32 count, u32 sequence

The simulator listens and QEMU connects; every request is acknowledged
before QEMU sends the next batch.
"""

from __future__ import annotations

import struct
from dataclasses import dataclass

from .protocol import ProtocolError

VERSION = 1
MAX_BATCH = 1024
REQUEST_MAGIC = b"TRFP"
REPLY_MAGIC = b"TRFA"

HEADER = struct.Struct("<4sIII")
REPLY = struct.Struct("<4sIII")
RECORD = struct.Struct("<Qq")

Q25 = 1 << 25


@dataclass(frozen=True)
class RFPLLRequest:
    sequence: int
    samples: tuple[tuple[int, int], ...]

    @property
    def count(self) -> int:
        return len(self.samples)


def decode_request(data: bytes) -> RFPLLRequest:
    """Decode and validate one complete ``TRFP`` request."""

    if len(data) < HEADER.size:
        raise ProtocolError(
            f"RFPLL request is {len(data)} bytes; expected at least "
            f"{HEADER.size}"
        )
    magic, version, count, sequence = HEADER.unpack_from(data, 0)
    if magic != REQUEST_MAGIC:
        raise ProtocolError(f"bad RFPLL request magic {magic!r}")
    if version != VERSION:
        raise ProtocolError(
            f"unsupported RFPLL protocol version {version} "
            f"(expected {VERSION})"
        )
    if not 1 <= count <= MAX_BATCH:
        raise ProtocolError(
            f"RFPLL batch count {count} outside 1..{MAX_BATCH}"
        )
    expected_size = HEADER.size + count * RECORD.size
    if len(data) != expected_size:
        raise ProtocolError(
            f"RFPLL request is {len(data)} bytes; expected {expected_size}"
        )
    samples: list[tuple[int, int]] = []
    previous_time: int | None = None
    for index in range(count):
        timestamp_ns, divider_q25 = RECORD.unpack_from(
            data, HEADER.size + index * RECORD.size
        )
        if previous_time is not None and timestamp_ns <= previous_time:
            raise ProtocolError(
                "RFPLL timestamps must be strictly increasing "
                f"(record {index}: {timestamp_ns} ns after {previous_time} ns)"
            )
        if not -(1 << 63) <= divider_q25 <= (1 << 63) - 1:
            raise ProtocolError("RFPLL divider out of signed 64-bit range")
        previous_time = timestamp_ns
        samples.append((timestamp_ns, divider_q25))
    return RFPLLRequest(sequence=sequence, samples=tuple(samples))


def encode_request(sequence: int, samples) -> bytes:
    """Encode a request (used by tests and by QEMU-protocol clients)."""

    samples = list(samples)
    if not 1 <= len(samples) <= MAX_BATCH:
        raise ProtocolError(
            f"RFPLL batch count {len(samples)} outside 1..{MAX_BATCH}"
        )
    out = bytearray(HEADER.size + len(samples) * RECORD.size)
    HEADER.pack_into(out, 0, REQUEST_MAGIC, VERSION, len(samples),
                     sequence & 0xFFFFFFFF)
    for index, (timestamp_ns, divider_q25) in enumerate(samples):
        RECORD.pack_into(out, HEADER.size + index * RECORD.size,
                         timestamp_ns, divider_q25)
    return bytes(out)


def encode_ack(sequence: int, count: int) -> bytes:
    if not 1 <= count <= MAX_BATCH:
        raise ProtocolError(f"RFPLL ack count {count} outside 1..{MAX_BATCH}")
    return REPLY.pack(REPLY_MAGIC, VERSION, count, sequence & 0xFFFFFFFF)


def decode_ack(data: bytes) -> tuple[int, int]:
    """Decode an acknowledgement; returns ``(sequence, count)``."""

    if len(data) != REPLY.size:
        raise ProtocolError(
            f"RFPLL ack is {len(data)} bytes; expected {REPLY.size}"
        )
    magic, version, count, sequence = REPLY.unpack(data)
    if magic != REPLY_MAGIC:
        raise ProtocolError(f"bad RFPLL ack magic {magic!r}")
    if version != VERSION:
        raise ProtocolError(f"bad RFPLL ack version {version}")
    if not 1 <= count <= MAX_BATCH:
        raise ProtocolError(f"bad RFPLL ack count {count}")
    return sequence, count


__all__ = [
    "HEADER",
    "MAX_BATCH",
    "Q25",
    "RECORD",
    "REPLY",
    "RFPLLRequest",
    "VERSION",
    "decode_ack",
    "decode_request",
    "encode_ack",
    "encode_request",
]
