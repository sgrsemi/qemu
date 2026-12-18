# SPDX-License-Identifier: GPL-2.0-or-later
"""Wire protocol of QEMU's ``tasman-adc`` external stimulus socket.

Version 1, all integers little-endian::

    request: "TADC", u32 version, u32 count (1..64), u32 sequence,
             count * u64 timestamp_ns
    reply:   "TADR", u32 version, u32 count, u32 sequence,
             count * i32 microvolts

The simulator listens and QEMU connects.  Timestamps may be in the future:
QEMU prefetches up to 64 ADC samples, which is why the simulator must be
able to predict the LO and IF over that interval.
"""

from __future__ import annotations

import math
import struct
from dataclasses import dataclass
from typing import Sequence

from .protocol import ProtocolError

VERSION = 1
MAX_BATCH = 64
REQUEST_MAGIC = b"TADC"
REPLY_MAGIC = b"TADR"

HEADER = struct.Struct("<4sIII")
REPLY = struct.Struct("<4sIII")
U64 = struct.Struct("<Q")
I32 = struct.Struct("<i")

INT32_MIN = -(1 << 31)
INT32_MAX = (1 << 31) - 1


@dataclass(frozen=True)
class ADCRequest:
    sequence: int
    timestamps_ns: tuple[int, ...]

    @property
    def count(self) -> int:
        return len(self.timestamps_ns)


def clamp_i32(value: float) -> int:
    """Round and clamp a microvolt value to the protocol's signed 32 bit."""

    if not math.isfinite(value):
        raise ProtocolError(f"non-finite ADC voltage {value!r}")
    rounded = int(round(value))
    return max(INT32_MIN, min(INT32_MAX, rounded))


def decode_request(data: bytes) -> ADCRequest:
    """Decode and validate one complete ``TADC`` request."""

    if len(data) < HEADER.size:
        raise ProtocolError(
            f"ADC request is {len(data)} bytes; expected at least "
            f"{HEADER.size}"
        )
    magic, version, count, sequence = HEADER.unpack_from(data, 0)
    if magic != REQUEST_MAGIC:
        raise ProtocolError(f"bad ADC request magic {magic!r}")
    if version != VERSION:
        raise ProtocolError(
            f"unsupported ADC protocol version {version} (expected {VERSION})"
        )
    if not 1 <= count <= MAX_BATCH:
        raise ProtocolError(f"ADC batch count {count} outside 1..{MAX_BATCH}")
    expected_size = HEADER.size + count * U64.size
    if len(data) != expected_size:
        raise ProtocolError(
            f"ADC request is {len(data)} bytes; expected {expected_size}"
        )
    timestamps = struct.unpack_from(f"<{count}Q", data, HEADER.size)
    for index in range(1, count):
        if timestamps[index] <= timestamps[index - 1]:
            raise ProtocolError(
                "ADC timestamps must be strictly increasing "
                f"(record {index}: {timestamps[index]} ns after "
                f"{timestamps[index - 1]} ns)"
            )
    return ADCRequest(sequence=sequence,
                      timestamps_ns=tuple(timestamps))


def encode_request(sequence: int, timestamps_ns: Sequence[int]) -> bytes:
    timestamps = list(timestamps_ns)
    if not 1 <= len(timestamps) <= MAX_BATCH:
        raise ProtocolError(
            f"ADC batch count {len(timestamps)} outside 1..{MAX_BATCH}"
        )
    for index in range(1, len(timestamps)):
        if timestamps[index] <= timestamps[index - 1]:
            raise ProtocolError("ADC timestamps must be strictly increasing")
    return HEADER.pack(REQUEST_MAGIC, VERSION, len(timestamps),
                       sequence & 0xFFFFFFFF) + struct.pack(
        f"<{len(timestamps)}Q", *timestamps
    )


def encode_reply(sequence: int, values_uv: Sequence[float]) -> bytes:
    values = list(values_uv)
    if not 1 <= len(values) <= MAX_BATCH:
        raise ProtocolError(
            f"ADC reply count {len(values)} outside 1..{MAX_BATCH}"
        )
    clamped = [clamp_i32(value) for value in values]
    return REPLY.pack(REPLY_MAGIC, VERSION, len(values),
                      sequence & 0xFFFFFFFF) + struct.pack(
        f"<{len(values)}i", *clamped
    )


def decode_reply(data: bytes) -> tuple[int, tuple[int, ...]]:
    if len(data) < REPLY.size:
        raise ProtocolError("truncated ADC reply header")
    magic, version, count, sequence = REPLY.unpack_from(data, 0)
    if magic != REPLY_MAGIC:
        raise ProtocolError(f"bad ADC reply magic {magic!r}")
    if version != VERSION:
        raise ProtocolError(f"bad ADC reply version {version}")
    if not 1 <= count <= MAX_BATCH:
        raise ProtocolError(f"bad ADC reply count {count}")
    expected = REPLY.size + count * I32.size
    if len(data) != expected:
        raise ProtocolError(
            f"ADC reply is {len(data)} bytes; expected {expected}"
        )
    values = struct.unpack_from(f"<{count}i", data, REPLY.size)
    return sequence, values


__all__ = [
    "ADCRequest",
    "HEADER",
    "I32",
    "INT32_MAX",
    "INT32_MIN",
    "MAX_BATCH",
    "REPLY",
    "U64",
    "VERSION",
    "clamp_i32",
    "decode_reply",
    "decode_request",
    "encode_reply",
    "encode_request",
]
