# SPDX-License-Identifier: GPL-2.0-or-later
"""Dual-socket server for the Tasman RFPLL and ADC external models.

The server listens on one endpoint for QEMU's RFPLL divisor stream and one
endpoint for the ADC stimulus protocol.  Each connection is handled by a
thread, and a single lock serialises access to the RF timeline and radar
model so that an ADC prefetch sees one consistent RF state.

Time synchronization is done with the QEMU virtual-clock timestamps carried
by both protocols, never with host wall-clock time:

* RFPLL batches advance the authoritative LO phase/frequency.
* An ADC request decides from the newest divider whether the LO is streaming
  at the request's current time, then evaluates the mixer at each requested
  timestamp.  Timestamps beyond the newest divider are extrapolated with the
  programmed sawtooth (or the pattern learned from the stream).
* The same ADC timestamp always produces the same receiver noise.
"""

from __future__ import annotations

import logging
import socket
import struct
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any

from . import adc_stream, rfpll_stream
from .config import SimulationConfig
from .physics import RadarModel
from .protocol import (
    PROTOCOL_HEADER,
    ProtocolError,
    StreamListener,
    read_exact,
)
from .rf_model import RFPhaseTimeline

LOG = logging.getLogger(__name__)

DEFAULT_RFPLL_ENDPOINT = "tcp:127.0.0.1:5555"
DEFAULT_ADC_ENDPOINT = "tcp:127.0.0.1:5556"

_REQUEST_HEADER = struct.Struct("<4sIII")


class RadarAmbience:
    """The RF timeline and radar model, serialised by one lock."""

    def __init__(self, config: SimulationConfig) -> None:
        self.config = config
        waveform = config.waveform
        self.rf = RFPhaseTimeline(
            period_ns=waveform.period_ns,
            plan=waveform.prediction_plan(),
            pll_batch_size=waveform.pll_batch_size,
        )
        self.radar = RadarModel(config)
        self.lock = threading.RLock()

    def reset_rf(self) -> None:
        with self.lock:
            self.rf.reset()

    def ingest_rfpll(self, samples) -> dict[str, Any]:
        with self.lock:
            before = self.rf.corrections
            self.rf.ingest_batch(samples)
            after = self.rf.corrections
            return {
                "corrections_delta": after - before,
                "samples": self.rf.samples,
                "segments": len(self.rf.segments),
                "gaps": self.rf.gaps,
                "restarts": self.rf.restarts,
                "last_t_ns": self.rf.last_t_ns,
                "last_divider_q25": self.rf.last_divider_q25,
                "last_frequency_hz": self.rf.last_frequency_hz,
                "corrections_total": after,
                "last_correction_q25": self.rf.last_correction_q25,
            }

    def adc_voltages(self, timestamps_ns) -> dict[str, Any]:
        timestamps = tuple(int(t) for t in timestamps_ns)
        with self.lock:
            rf_on = self.rf.is_active_at(timestamps[0]) if timestamps else False
            last_t = self.rf.last_t_ns
            values: list[float] = []
            max_if = 0.0
            clipped = 0
            predicted = 0
            active_samples = 0
            vref = self.config.receiver.vref_uv
            for timestamp in timestamps:
                result = self.radar.adc_voltage_uv(timestamp, self.rf,
                                                    rf_on=rf_on)
                values.append(result.voltage_uv)
                if abs(result.if_uv) > max_if:
                    max_if = abs(result.if_uv)
                if result.voltage_uv < 0.0 or result.voltage_uv > vref:
                    clipped += 1
                if result.rf_active:
                    active_samples += 1
                if rf_on and (last_t is None or timestamp > last_t):
                    predicted += 1
            return {
                "values_uv": tuple(values),
                "rf_on": rf_on,
                "max_if_uv": max_if,
                "clipped": clipped,
                "predicted_samples": predicted,
                "active_samples": active_samples,
                "last_rf_t_ns": last_t,
            }


@dataclass
class _Stats:
    started_at: float = field(default_factory=time.monotonic)
    rfpll_connected: bool = False
    rfpll_peer: str = ""
    rfpll_batches: int = 0
    rfpll_samples: int = 0
    rfpll_last_seq: int | None = None
    rfpll_last_t_ns: int | None = None
    rfpll_last_divider_q25: int | None = None
    rfpll_last_freq_hz: float | None = None
    rfpll_corrections: int = 0
    rfpll_segments: int = 0
    rfpll_gaps: int = 0
    rfpll_restarts: int = 0
    adc_connected: bool = False
    adc_peer: str = ""
    adc_batches: int = 0
    adc_samples: int = 0
    adc_last_seq: int | None = None
    adc_last_t_ns: int | None = None
    adc_last_timestamps_ns: tuple[int, ...] = ()
    adc_last_values_uv: tuple[float, ...] = ()
    adc_last_rf_on: bool = False
    adc_last_max_if_uv: float = 0.0
    adc_last_clipped: int = 0
    adc_predicted_samples: int = 0
    adc_active_samples: int = 0
    adc_inactive_batches: int = 0
    errors: int = 0
    last_error: str = ""
    rf_trace: deque[tuple[int, int]] = field(
        default_factory=lambda: deque(maxlen=2048)
    )


class RadarStreamServer:
    """Serve the RFPLL and ADC protocols for one QEMU instance."""

    def __init__(
        self,
        config: SimulationConfig,
        *,
        rfpll_endpoint: str = DEFAULT_RFPLL_ENDPOINT,
        adc_endpoint: str = DEFAULT_ADC_ENDPOINT,
        logger: logging.Logger | None = None,
    ) -> None:
        self.config = config
        self.ambience = RadarAmbience(config)
        self.log = logger or LOG
        self._requested_rfpll_endpoint = rfpll_endpoint
        self._requested_adc_endpoint = adc_endpoint
        self._stats = _Stats()
        self._stats_lock = threading.Lock()
        self._stop = threading.Event()
        self._started = False
        self._rfpll_listener: StreamListener | None = None
        self._adc_listener: StreamListener | None = None
        self._accept_threads: list[threading.Thread] = []
        self._handler_threads: list[threading.Thread] = []
        self._sockets: set[socket.socket] = set()
        self._rfpll_token: object | None = None
        self._adc_token: object | None = None
        self.rfpll_endpoint = rfpll_endpoint
        self.adc_endpoint = adc_endpoint

    # -- lifecycle ------------------------------------------------------
    @property
    def started(self) -> bool:
        return self._started

    def start(self) -> None:
        if self._started:
            return
        self._stop.clear()
        self._stats = _Stats()
        self.ambience.reset_rf()
        listeners: list[StreamListener] = []
        try:
            rfpll_listener = StreamListener(self._requested_rfpll_endpoint)
            listeners.append(rfpll_listener)
            adc_listener = StreamListener(self._requested_adc_endpoint)
            listeners.append(adc_listener)
        except Exception:
            for listener in listeners:
                listener.close()
            raise
        self._rfpll_listener = rfpll_listener
        self._adc_listener = adc_listener
        self.rfpll_endpoint = rfpll_listener.endpoint
        self.adc_endpoint = adc_listener.endpoint
        self._started = True
        for kind, listener in (("rfpll", rfpll_listener),
                               ("adc", adc_listener)):
            thread = threading.Thread(
                target=self._accept_loop,
                args=(kind, listener),
                name=f"tasman-radar-{kind}-accept",
                daemon=True,
            )
            self._accept_threads.append(thread)
            thread.start()
        self.log.info("RFPLL model listening on %s", self.rfpll_endpoint)
        self.log.info("ADC stimulus listening on %s", self.adc_endpoint)

    def stop(self) -> None:
        if not self._started and not self._accept_threads:
            return
        self._stop.set()
        for listener in (self._rfpll_listener, self._adc_listener):
            if listener is not None:
                listener.close()
        with self._stats_lock:
            sockets = list(self._sockets)
        for sock in sockets:
            try:
                sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass
            try:
                sock.close()
            except OSError:
                pass
        for thread in self._accept_threads:
            thread.join(timeout=1.0)
        for thread in list(self._handler_threads):
            thread.join(timeout=1.0)
        self._accept_threads.clear()
        self._handler_threads.clear()
        self._rfpll_listener = None
        self._adc_listener = None
        self._started = False
        with self._stats_lock:
            self._stats.rfpll_connected = False
            self._stats.adc_connected = False

    def __enter__(self) -> "RadarStreamServer":
        self.start()
        return self

    def __exit__(self, exc_type, exc, traceback) -> None:
        self.stop()

    # -- configuration helpers -----------------------------------------
    def qemu_arguments(self) -> list[str]:
        waveform = self.config.waveform
        return [
            "-global", f"tasman-rfpll.model={self.rfpll_endpoint}",
            "-global", f"tasman-rfpll.batch-size={waveform.pll_batch_size}",
            "-global", f"tasman-adc.stimulus={self.adc_endpoint}",
        ]

    def qemu_argument_string(self) -> str:
        return " ".join(self.qemu_arguments())

    # -- accept / connection loops -------------------------------------
    def _accept_loop(self, kind: str, listener: StreamListener) -> None:
        while not self._stop.is_set():
            try:
                conn = listener.accept()
            except Exception as exc:  # listener is unexpectedly broken
                if not self._stop.is_set():
                    self._record_error(f"{kind} accept failed: {exc}")
                break
            if conn is None:
                continue
            try:
                peer = repr(conn.getpeername())
            except OSError:
                peer = ""
            with self._stats_lock:
                self._sockets.add(conn)
                if kind == "rfpll":
                    token = object()
                    self._rfpll_token = token
                    self._stats.rfpll_connected = True
                    self._stats.rfpll_peer = peer
                else:
                    token = object()
                    self._adc_token = token
                    self._stats.adc_connected = True
                    self._stats.adc_peer = peer
                    rfpll_online = self._stats.rfpll_connected
            # A new RFPLL connection is a new emulation session.  If the ADC
            # connects first (firmware starts sampling before enabling the
            # PLL), there is no RFPLL connection yet, so clear stale RF too.
            if kind == "rfpll" or not rfpll_online:
                self.ambience.reset_rf()
            handler = threading.Thread(
                target=self._serve_connection,
                args=(kind, conn, peer, token),
                name=f"tasman-radar-{kind}-client",
                daemon=True,
            )
            with self._stats_lock:
                self._handler_threads = [
                    thread for thread in self._handler_threads if thread.is_alive()
                ]
                self._handler_threads.append(handler)
            handler.start()

    def _finish_connection(self, kind: str, conn: socket.socket,
                           token: object) -> None:
        try:
            conn.close()
        except OSError:
            pass
        with self._stats_lock:
            self._sockets.discard(conn)
            if kind == "rfpll":
                if self._rfpll_token is token:
                    self._stats.rfpll_connected = False
            else:
                if self._adc_token is token:
                    self._stats.adc_connected = False

    def _serve_connection(self, kind: str, conn: socket.socket, peer: str,
                          token: object) -> None:
        expected_sequence: int | None = None
        try:
            while not self._stop.is_set():
                header = read_exact(conn, PROTOCOL_HEADER)
                if header is None:
                    return
                magic, version, count, sequence = _REQUEST_HEADER.unpack(header)
                if kind == "rfpll":
                    if magic != rfpll_stream.REQUEST_MAGIC:
                        raise ProtocolError(f"bad RFPLL magic {magic!r}")
                    if version != rfpll_stream.VERSION:
                        raise ProtocolError(f"bad RFPLL version {version}")
                    if not 1 <= count <= rfpll_stream.MAX_BATCH:
                        raise ProtocolError(f"bad RFPLL count {count}")
                    body = read_exact(conn, count * rfpll_stream.RECORD.size)
                    if body is None:
                        raise ProtocolError("truncated RFPLL request body")
                    request = rfpll_stream.decode_request(header + body)
                    self._check_sequence(kind, expected_sequence, sequence)
                    expected_sequence = (sequence + 1) & 0xFFFFFFFF
                    result = self.ambience.ingest_rfpll(request.samples)
                    self._update_after_rfpll(request, result)
                    conn.sendall(rfpll_stream.encode_ack(
                        request.sequence, request.count
                    ))
                else:
                    if magic != adc_stream.REQUEST_MAGIC:
                        raise ProtocolError(f"bad ADC magic {magic!r}")
                    if version != adc_stream.VERSION:
                        raise ProtocolError(f"bad ADC version {version}")
                    if not 1 <= count <= adc_stream.MAX_BATCH:
                        raise ProtocolError(f"bad ADC count {count}")
                    body = read_exact(conn, count * adc_stream.U64.size)
                    if body is None:
                        raise ProtocolError("truncated ADC request body")
                    request = adc_stream.decode_request(header + body)
                    self._check_sequence(kind, expected_sequence, sequence)
                    expected_sequence = (sequence + 1) & 0xFFFFFFFF
                    result = self.ambience.adc_voltages(
                        request.timestamps_ns
                    )
                    self._update_after_adc(request, result)
                    conn.sendall(adc_stream.encode_reply(
                        request.sequence, result["values_uv"]
                    ))
        except (ProtocolError, OSError, ConnectionError) as exc:
            if not self._stop.is_set():
                self._record_error(f"{kind} client {peer}: {exc}")
                self.log.warning("%s client %s: %s", kind, peer, exc)
        except Exception as exc:  # keep the server alive on programming errors
            self._record_error(f"{kind} client {peer}: {exc!r}")
            self.log.exception("%s client %s failed", kind, peer)
        finally:
            self._finish_connection(kind, conn, token)

    def _check_sequence(self, kind: str, expected: int | None,
                        sequence: int) -> None:
        if expected is not None and sequence != expected:
            self.log.warning(
                "%s sequence %d, expected %d", kind, sequence, expected
            )

    # -- stats ----------------------------------------------------------
    def _record_error(self, message: str) -> None:
        with self._stats_lock:
            self._stats.errors += 1
            self._stats.last_error = message
        self.log.error("%s", message)

    def _update_after_rfpll(self, request: rfpll_stream.RFPLLRequest,
                            result: dict[str, Any]) -> None:
        with self._stats_lock:
            stats = self._stats
            stats.rfpll_batches += 1
            stats.rfpll_samples += request.count
            stats.rfpll_last_seq = request.sequence
            stats.rfpll_last_t_ns = result["last_t_ns"]
            stats.rfpll_last_divider_q25 = result["last_divider_q25"]
            stats.rfpll_last_freq_hz = result["last_frequency_hz"]
            stats.rfpll_corrections = result["corrections_total"]
            stats.rfpll_segments = result["segments"]
            stats.rfpll_gaps = result["gaps"]
            stats.rfpll_restarts = result["restarts"]
            stats.rf_trace.extend(request.samples)

    def _update_after_adc(self, request: adc_stream.ADCRequest,
                          result: dict[str, Any]) -> None:
        with self._stats_lock:
            stats = self._stats
            stats.adc_batches += 1
            stats.adc_samples += request.count
            stats.adc_last_seq = request.sequence
            stats.adc_last_t_ns = request.timestamps_ns[-1]
            stats.adc_last_timestamps_ns = tuple(request.timestamps_ns)
            stats.adc_last_values_uv = tuple(result["values_uv"])
            stats.adc_last_rf_on = bool(result["rf_on"])
            stats.adc_last_max_if_uv = float(result["max_if_uv"])
            stats.adc_last_clipped = int(result["clipped"])
            stats.adc_predicted_samples += int(result["predicted_samples"])
            stats.adc_active_samples += int(result["active_samples"])
            if not result["rf_on"]:
                stats.adc_inactive_batches += 1

    def stats_snapshot(self) -> dict[str, Any]:
        with self._stats_lock:
            stats = self._stats
            snapshot = {
                "started_at": stats.started_at,
                "uptime_s": time.monotonic() - stats.started_at,
                "rfpll_connected": stats.rfpll_connected,
                "rfpll_peer": stats.rfpll_peer,
                "rfpll_batches": stats.rfpll_batches,
                "rfpll_samples": stats.rfpll_samples,
                "rfpll_last_seq": stats.rfpll_last_seq,
                "rfpll_last_t_ns": stats.rfpll_last_t_ns,
                "rfpll_last_divider_q25": stats.rfpll_last_divider_q25,
                "rfpll_last_freq_hz": stats.rfpll_last_freq_hz,
                "rfpll_corrections": stats.rfpll_corrections,
                "rfpll_segments": stats.rfpll_segments,
                "rfpll_gaps": stats.rfpll_gaps,
                "rfpll_restarts": stats.rfpll_restarts,
                "adc_connected": stats.adc_connected,
                "adc_peer": stats.adc_peer,
                "adc_batches": stats.adc_batches,
                "adc_samples": stats.adc_samples,
                "adc_last_seq": stats.adc_last_seq,
                "adc_last_t_ns": stats.adc_last_t_ns,
                "adc_last_timestamps_ns": stats.adc_last_timestamps_ns,
                "adc_last_values_uv": stats.adc_last_values_uv,
                "adc_last_rf_on": stats.adc_last_rf_on,
                "adc_last_max_if_uv": stats.adc_last_max_if_uv,
                "adc_last_clipped": stats.adc_last_clipped,
                "adc_predicted_samples": stats.adc_predicted_samples,
                "adc_active_samples": stats.adc_active_samples,
                "adc_inactive_batches": stats.adc_inactive_batches,
                "errors": stats.errors,
                "last_error": stats.last_error,
                "rf_trace": list(stats.rf_trace),
            }
        snapshot["rfpll_endpoint"] = self.rfpll_endpoint
        snapshot["adc_endpoint"] = self.adc_endpoint
        snapshot["started"] = self._started
        return snapshot


__all__ = [
    "DEFAULT_ADC_ENDPOINT",
    "DEFAULT_RFPLL_ENDPOINT",
    "RadarAmbience",
    "RadarStreamServer",
]
