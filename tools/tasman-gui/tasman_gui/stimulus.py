# SPDX-License-Identifier: GPL-2.0-or-later
"""ADC1 external-stimulus server for the Tasman emulator.

QEMU's ``tasman-adc`` device can fetch analog samples from a Unix stream
socket or a TCP socket.  This module implements the version 1 protocol and a
small deterministic waveform generator.  It has no Qt dependency so it can be
used (and tested) independently of the GUI.
"""

from __future__ import annotations

import logging
import math
import os
import socket
import struct
import threading
from dataclasses import dataclass, replace
from typing import Callable, Iterable, Sequence

LOG = logging.getLogger(__name__)

PROTOCOL_VERSION = 1
MAX_BATCH = 64
REQUEST_MAGIC = b"TADC"
REPLY_MAGIC = b"TADR"
HEADER = struct.Struct("<4sIII")
U64 = struct.Struct("<Q")
I32 = struct.Struct("<i")

INT32_MIN = -(2**31)
INT32_MAX = 2**31 - 1
UINT64_MASK = 2**64 - 1

WAVEFORM_SHAPES = ("sine", "square", "sawtooth", "triangle", "dc")


class StimulusProtocolError(ValueError):
    """Raised for a malformed stimulus request."""


class StimulusError(RuntimeError):
    """Raised when the stimulus server cannot be started or used."""


@dataclass(frozen=True)
class StimulusRequest:
    """A decoded request from the ADC model."""

    sequence: int
    timestamps_ns: tuple[int, ...]

    @property
    def count(self) -> int:
        return len(self.timestamps_ns)


@dataclass(frozen=True)
class StimulusStats:
    """A snapshot of server activity, safe to read from any thread."""

    running: bool = False
    connected: bool = False
    batches: int = 0
    samples: int = 0
    last_sequence: int | None = None
    last_values_uv: tuple[int, ...] = ()
    last_timestamps_ns: tuple[int, ...] = ()
    last_error: str = ""
    last_peer: str = ""


def clamp_i32(value: int) -> int:
    return max(INT32_MIN, min(INT32_MAX, int(value)))


def decode_request(data: bytes) -> StimulusRequest:
    """Decode and validate one complete ``TADC`` request."""

    if len(data) < HEADER.size:
        raise StimulusProtocolError(
            f"request is {len(data)} bytes; expected at least {HEADER.size}"
        )
    magic, version, count, sequence = HEADER.unpack_from(data, 0)
    if magic != REQUEST_MAGIC:
        raise StimulusProtocolError(f"bad request magic {magic!r}")
    if version != PROTOCOL_VERSION:
        raise StimulusProtocolError(
            f"unsupported protocol version {version} (expected {PROTOCOL_VERSION})"
        )
    if not 1 <= count <= MAX_BATCH:
        raise StimulusProtocolError(
            f"batch count {count} outside 1..{MAX_BATCH}"
        )
    expected_size = HEADER.size + count * U64.size
    if len(data) != expected_size:
        raise StimulusProtocolError(
            f"request is {len(data)} bytes; expected {expected_size}"
        )
    timestamps = struct.unpack_from(f"<{count}Q", data, HEADER.size)
    return StimulusRequest(sequence=sequence, timestamps_ns=tuple(timestamps))


def encode_reply(sequence: int, values_uv: Sequence[int]) -> bytes:
    """Encode one ``TADR`` reply, clamping voltages to signed 32 bits."""

    count = len(values_uv)
    if not 1 <= count <= MAX_BATCH:
        raise StimulusProtocolError(
            f"reply count {count} outside 1..{MAX_BATCH}"
        )
    clamped = [clamp_i32(value) for value in values_uv]
    return HEADER.pack(
        REPLY_MAGIC, PROTOCOL_VERSION, count, sequence & 0xFFFFFFFF
    ) + struct.pack(f"<{count}i", *clamped)


@dataclass(frozen=True)
class Waveform:
    """A deterministic voltage waveform sampled at requested timestamps.

    ``frequency_hz``, ``amplitude_uv``, ``offset_uv`` and ``noise_uv`` are in
    microvolts, matching the QEMU stimulus protocol.  ``phase_cycles`` is an
    initial phase expressed in cycles; 0.25 is a quarter of a period.
    """

    shape: str = "sine"
    frequency_hz: float = 10_000.0
    amplitude_uv: float = 600_000.0
    offset_uv: float = 600_000.0
    phase_cycles: float = 0.0
    noise_uv: float = 0.0
    seed: int = 0

    def __post_init__(self) -> None:
        if self.shape not in WAVEFORM_SHAPES:
            raise ValueError(
                f"waveform shape must be one of {', '.join(WAVEFORM_SHAPES)}"
            )
        for name in (
            "frequency_hz",
            "amplitude_uv",
            "offset_uv",
            "phase_cycles",
            "noise_uv",
        ):
            value = getattr(self, name)
            if not math.isfinite(value):
                raise ValueError(f"{name} must be a finite number")
        if self.frequency_hz < 0:
            raise ValueError("frequency must be non-negative")
        if self.amplitude_uv < 0:
            raise ValueError("amplitude must be non-negative")
        if self.noise_uv < 0:
            raise ValueError("noise amplitude must be non-negative")
        if not isinstance(self.seed, int):
            raise ValueError("noise seed must be an integer")

    def phase_at(self, t_ns: float) -> float:
        if self.frequency_hz <= 0:
            return 0.0
        return (t_ns * self.frequency_hz / 1e9 + self.phase_cycles) % 1.0

    def _noise_unit(self, t_ns: int) -> float:
        """A deterministic value in [-1, 1) keyed by seed and timestamp."""

        x = (int(t_ns) ^ (self.seed & UINT64_MASK)) & UINT64_MASK
        x = (x + 0x9E3779B97F4A7C15) & UINT64_MASK
        x = ((x ^ (x >> 30)) * 0xBF58476D1CE4E5B9) & UINT64_MASK
        x = ((x ^ (x >> 27)) * 0x94D049BB133111EB) & UINT64_MASK
        x ^= x >> 31
        # 53 random-ish bits to a double in [0, 1), then map to [-1, 1).
        return ((x >> 11) * (1.0 / (1 << 53))) * 2.0 - 1.0

    def voltage_float_at(self, t_ns: int | float) -> float:
        """Return the (unclamped) voltage in microvolts at ``t_ns``."""

        if self.shape == "dc":
            base = self.offset_uv
        else:
            phase = self.phase_at(float(t_ns))
            if self.shape == "sine":
                base = self.offset_uv + self.amplitude_uv * math.sin(
                    2.0 * math.pi * phase
                )
            elif self.shape == "square":
                base = self.offset_uv + (
                    self.amplitude_uv if phase < 0.5 else -self.amplitude_uv
                )
            elif self.shape == "sawtooth":
                base = self.offset_uv + self.amplitude_uv * (2.0 * phase - 1.0)
            else:  # triangle
                base = self.offset_uv + self.amplitude_uv * (
                    4.0 * abs(phase - 0.5) - 1.0
                )
        if self.noise_uv:
            base += self.noise_uv * self._noise_unit(int(t_ns))
        return base

    def voltage_at(self, t_ns: int | float) -> int:
        """Return the signed 32-bit microvolt value sent to QEMU."""

        return clamp_i32(round(self.voltage_float_at(t_ns)))

    def samples(self, timestamps_ns: Iterable[int]) -> list[int]:
        return [self.voltage_at(t) for t in timestamps_ns]


def _recv_exact(conn: socket.socket, size: int) -> bytes | None:
    data = bytearray()
    while len(data) < size:
        try:
            chunk = conn.recv(size - len(data))
        except (ConnectionResetError, ConnectionAbortedError, OSError):
            return None
        if not chunk:
            return None
        data += chunk
    return bytes(data)


class ADCStimulusServer:
    """A single-client TCP/Unix stimulus server speaking the TADC protocol.

    The listening socket is bound synchronously in :meth:`start`, so the
    returned endpoint can be passed to QEMU immediately.  Responses are
    generated in a daemon thread.
    """

    def __init__(
        self,
        waveform: Waveform,
        *,
        host: str = "127.0.0.1",
        port: int = 0,
        unix_path: str | None = None,
        on_event: Callable[[str, dict], None] | None = None,
    ) -> None:
        if unix_path is None and not host:
            raise ValueError("host must not be empty for a TCP server")
        self._waveform = waveform
        self._host = host
        self._port = int(port)
        self._unix_path = unix_path
        self._on_event = on_event
        self._lock = threading.Lock()
        self._stats = StimulusStats()
        self._listener: socket.socket | None = None
        self._connection: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._endpoint: str | None = None

    # -- properties ----------------------------------------------------
    @property
    def endpoint(self) -> str | None:
        return self._endpoint

    @property
    def waveform(self) -> Waveform:
        return self._waveform

    @property
    def is_running(self) -> bool:
        thread = self._thread
        return thread is not None and thread.is_alive() and not self._stop.is_set()

    @property
    def stats(self) -> StimulusStats:
        with self._lock:
            return self._stats

    # -- lifecycle -----------------------------------------------------
    def start(self) -> str:
        """Bind/listen and start the worker thread, returning the endpoint."""

        if self.is_running:
            raise StimulusError("Stimulus server is already running.")

        family = socket.AF_UNIX if self._unix_path else (
            socket.AF_INET6 if ":" in self._host else socket.AF_INET
        )
        listener = socket.socket(family, socket.SOCK_STREAM)
        try:
            if family != socket.AF_UNIX:
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            if self._unix_path:
                if os.path.exists(self._unix_path):
                    os.unlink(self._unix_path)
                listener.bind(self._unix_path)
                self._endpoint = self._unix_path
            else:
                listener.bind((self._host, self._port))
                bound = listener.getsockname()
                self._port = bound[1]
                host = self._host
                if family == socket.AF_INET6:
                    self._endpoint = f"tcp:[{host}]:{self._port}"
                else:
                    self._endpoint = f"tcp:{host}:{self._port}"
            listener.listen(1)
            listener.settimeout(0.2)
        except OSError as exc:
            listener.close()
            if self._unix_path and os.path.exists(self._unix_path):
                try:
                    os.unlink(self._unix_path)
                except OSError:
                    pass
            raise StimulusError(
                f"Cannot listen on {self._unix_path or self._host}: {exc}"
            ) from exc

        self._listener = listener
        self._stop.clear()
        with self._lock:
            self._stats = replace(
                self._stats,
                running=True,
                connected=False,
                last_error="",
                last_peer="",
            )
        self._thread = threading.Thread(
            target=self._accept_loop, name="adc-stimulus", daemon=True
        )
        self._thread.start()
        self._notify("listening", {"endpoint": self._endpoint})
        return self._endpoint or ""

    def stop(self) -> None:
        """Stop listening, close the active connection and join the worker."""

        self._stop.set()
        listener = self._listener
        self._listener = None
        if listener is not None:
            try:
                listener.close()
            except OSError:
                pass
        connection = self._connection
        self._connection = None
        if connection is not None:
            try:
                connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                connection.close()
            except OSError:
                pass
        thread = self._thread
        self._thread = None
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)
        with self._lock:
            self._stats = replace(self._stats, running=False, connected=False)
        if self._unix_path and os.path.exists(self._unix_path):
            try:
                os.unlink(self._unix_path)
            except OSError:
                pass

    close = stop

    # -- internals -----------------------------------------------------
    def _notify(self, event: str, payload: dict) -> None:
        callback = self._on_event
        if callback is None:
            return
        try:
            callback(event, payload)
        except Exception:  # pragma: no cover - callback is application code
            LOG.exception("stimulus event callback failed")

    def _record_error(self, message: str) -> None:
        with self._lock:
            self._stats = replace(self._stats, last_error=message)

    def _accept_loop(self) -> None:
        listener = self._listener
        assert listener is not None
        try:
            while not self._stop.is_set():
                try:
                    connection, address = listener.accept()
                except socket.timeout:
                    continue
                except OSError:
                    break
                peer = self._format_peer(address)
                with self._lock:
                    self._connection = connection
                    self._stats = replace(
                        self._stats,
                        connected=True,
                        last_peer=peer,
                        last_error="",
                    )
                self._notify("connected", {"peer": peer})
                try:
                    self._serve(connection)
                except StimulusProtocolError as exc:
                    if not self._stop.is_set():
                        self._record_error(str(exc))
                        self._notify("error", {"message": str(exc)})
                except OSError as exc:
                    if not self._stop.is_set():
                        self._record_error(f"connection error: {exc}")
                        self._notify("error", {"message": f"connection error: {exc}"})
                except Exception as exc:  # pragma: no cover - defensive
                    LOG.exception("unexpected stimulus server error")
                    if not self._stop.is_set():
                        self._record_error(str(exc))
                        self._notify("error", {"message": str(exc)})
                finally:
                    with self._lock:
                        self._connection = None
                        self._stats = replace(self._stats, connected=False)
                    try:
                        connection.close()
                    except OSError:
                        pass
                    self._notify("disconnected", {"peer": peer})
        finally:
            with self._lock:
                self._stats = replace(
                    self._stats, running=False, connected=False
                )

    @staticmethod
    def _format_peer(address) -> str:
        if isinstance(address, tuple) and len(address) >= 2:
            return f"{address[0]}:{address[1]}"
        return str(address)

    def _serve(self, connection: socket.socket) -> None:
        expected_sequence: int | None = None
        while not self._stop.is_set():
            header = _recv_exact(connection, HEADER.size)
            if header is None:
                return
            magic, version, count, sequence = HEADER.unpack(header)
            if magic != REQUEST_MAGIC:
                raise StimulusProtocolError(f"bad request magic {magic!r}")
            if version != PROTOCOL_VERSION:
                raise StimulusProtocolError(
                    f"unsupported protocol version {version}"
                )
            if not 1 <= count <= MAX_BATCH:
                raise StimulusProtocolError(
                    f"batch count {count} outside 1..{MAX_BATCH}"
                )
            body = _recv_exact(connection, count * U64.size)
            if body is None:
                raise StimulusProtocolError("truncated request body")
            request = decode_request(header + body)
            if expected_sequence is not None and sequence != expected_sequence:
                self._notify(
                    "warning",
                    {
                        "message": (
                            f"sequence {sequence} received, expected "
                            f"{expected_sequence}"
                        )
                    },
                )
            expected_sequence = (sequence + 1) & 0xFFFFFFFF

            values = self._waveform.samples(request.timestamps_ns)
            connection.sendall(encode_reply(sequence, values))
            with self._lock:
                self._stats = replace(
                    self._stats,
                    batches=self._stats.batches + 1,
                    samples=self._stats.samples + request.count,
                    last_sequence=sequence,
                    last_values_uv=tuple(values),
                    last_timestamps_ns=request.timestamps_ns,
                )
