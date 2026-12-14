# SPDX-License-Identifier: GPL-2.0-or-later
"""Shared socket helpers for the Tasman stream protocols.

Both external-model interfaces use a request/reply byte stream with a
little-endian header and a fixed-size body.  Endpoints are either
``tcp:HOST:PORT`` (plain TCP, including IPv6 in brackets) or a Unix-domain
socket path.  The simulator is always the listening server; QEMU connects
to it.
"""

from __future__ import annotations

import os
import socket
from dataclasses import dataclass

PROTOCOL_HEADER = 16
IO_TIMEOUT = 5.0


class ProtocolError(ValueError):
    """Raised when a peer sends a malformed or inconsistent message."""


class EndpointError(RuntimeError):
    """Raised when a listen endpoint cannot be created."""


def read_exact(conn: socket.socket, size: int) -> bytes | None:
    """Read exactly ``size`` bytes.

    Returns ``None`` for a clean end-of-stream before the first byte and
    raises :class:`ProtocolError` for a truncated message.
    """

    if size < 0:
        raise ProtocolError("negative read size")
    data = bytearray()
    while len(data) < size:
        try:
            part = conn.recv(size - len(data))
        except (ConnectionResetError, BrokenPipeError) as exc:
            raise ProtocolError(f"connection reset: {exc}") from exc
        if not part:
            if not data:
                return None
            raise ProtocolError(
                f"connection closed after {len(data)} of {size} bytes"
            )
        data += part
    return bytes(data)


@dataclass(frozen=True)
class Endpoint:
    """A parsed listen endpoint."""

    endpoint: str
    kind: str
    host: str | None = None
    port: int | None = None
    path: str | None = None


def parse_endpoint(text: str) -> Endpoint:
    text = (text or "").strip()
    if not text:
        raise EndpointError("empty endpoint")
    if text.startswith("tcp:"):
        rest = text[4:]
        host, separator, port_text = rest.rpartition(":")
        if not separator:
            raise EndpointError(f"expected tcp:HOST:PORT, got {text!r}")
        host = host.strip("[]") or "127.0.0.1"
        try:
            port = int(port_text, 10)
        except ValueError as exc:
            raise EndpointError(f"invalid TCP port in {text!r}") from exc
        if not 0 <= port <= 65535:
            raise EndpointError(f"TCP port out of range in {text!r}")
        return Endpoint(text, "tcp", host=host, port=port)
    path = text
    if os.path.isdir(path):
        raise EndpointError(f"Unix socket path is a directory: {path}")
    if len(os.fsencode(path)) > 107:
        raise EndpointError("Unix socket path is too long")
    return Endpoint(text, "unix", path=path)


class StreamListener:
    """A bound TCP or Unix listening socket with a canonical endpoint name."""

    def __init__(self, endpoint: str) -> None:
        spec = parse_endpoint(endpoint)
        self.kind = spec.kind
        self.unix_path = spec.path
        self._listener = self._create(spec)
        self._closed = False
        if spec.kind == "tcp":
            address = self._listener.getsockname()
            host = spec.host or "127.0.0.1"
            port = address[1]
            shown = f"[{host}]" if ":" in host else host
            self.endpoint = f"tcp:{shown}:{port}"
        else:
            self.endpoint = spec.endpoint or ""

    @staticmethod
    def _create(spec: Endpoint) -> socket.socket:
        if spec.kind == "tcp":
            assert spec.host is not None and spec.port is not None
            family = socket.AF_INET6 if ":" in spec.host else socket.AF_INET
            try:
                listener = socket.socket(family, socket.SOCK_STREAM)
            except OSError as exc:
                raise EndpointError(
                    f"cannot create listener for {spec.endpoint}: {exc}"
                ) from exc
            try:
                listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                if family == socket.AF_INET6:
                    # Keep IPv4 and IPv6 listeners independent when the user
                    # explicitly chose an address family.
                    try:
                        listener.setsockopt(socket.IPPROTO_IPV6,
                                            socket.IPV6_V6ONLY, 1)
                    except OSError:
                        pass
                listener.bind((spec.host, spec.port))
                listener.listen(4)
            except OSError as exc:
                listener.close()
                raise EndpointError(
                    f"cannot bind {spec.endpoint}: {exc}"
                ) from exc
            listener.settimeout(0.25)
            return listener

        assert spec.path is not None
        try:
            if os.path.exists(spec.path):
                os.unlink(spec.path)
        except OSError as exc:
            raise EndpointError(
                f"cannot remove stale socket {spec.path}: {exc}"
            ) from exc
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        try:
            listener.bind(spec.path)
            listener.listen(4)
        except OSError as exc:
            listener.close()
            raise EndpointError(
                f"cannot bind Unix socket {spec.path}: {exc}"
            ) from exc
        listener.settimeout(0.25)
        return listener

    def accept(self) -> socket.socket | None:
        """Accept one connection, returning ``None`` on the listen timeout."""

        try:
            conn, _ = self._listener.accept()
        except socket.timeout:
            return None
        except OSError:
            if self._closed:
                return None
            raise
        if self.kind == "tcp":
            try:
                conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            except OSError:
                pass
        conn.settimeout(None)
        return conn

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._listener.close()
        except OSError:
            pass
        if self.kind == "unix" and self.unix_path:
            try:
                if os.path.exists(self.unix_path):
                    os.unlink(self.unix_path)
            except OSError:
                pass


__all__ = [
    "Endpoint",
    "EndpointError",
    "IO_TIMEOUT",
    "PROTOCOL_HEADER",
    "ProtocolError",
    "StreamListener",
    "parse_endpoint",
    "read_exact",
]
