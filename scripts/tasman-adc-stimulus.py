#!/usr/bin/env python3
"""Standalone external voltage source for the Tasman ADC1 stimulus protocol.

Listens on a Unix socket (default) or TCP; QEMU (-global tasman-adc.stimulus=PATH or tcp:HOST:PORT) connects
and sends batches of virtual timestamps (ns). This program answers each
batch with one signed microvolt value per timestamp.

Protocol version 1 (all fields little-endian):
  request: "TADC", u32 version, u32 count (1-64), u32 sequence,
           count * u64 timestamp_ns
  reply:   "TADR", u32 version, u32 count, u32 sequence,
           count * i32 microvolts

Start this program before QEMU, and do not depend on QMP while a request is
outstanding.
"""

import argparse
import math
import os
import signal
import socket
import struct
import sys

VERSION = 1
MAX_COUNT = 64
HEADER = struct.Struct("<4sIII")


def read_exact(conn, length):
    data = bytearray()
    while len(data) < length:
        part = conn.recv(length - len(data))
        if not part:
            return None
        data += part
    return bytes(data)


def make_waveform(args):
    offset = args.offset_uv
    amp = args.amplitude_uv
    period_ns = 1e9 / args.freq if args.freq > 0 else 0.0

    def phase(t_ns):
        return ((t_ns / period_ns) + args.phase) % 1.0 if period_ns else 0.0

    if args.waveform == "dc":
        return lambda t: offset
    if args.waveform == "sine":
        return lambda t: offset + amp * math.sin(2 * math.pi * phase(t))
    if args.waveform == "square":
        return lambda t: offset + (amp if phase(t) < 0.5 else -amp)
    if args.waveform == "sawtooth":
        return lambda t: offset + amp * (2 * phase(t) - 1)
    # triangle
    return lambda t: offset + amp * (4 * abs(phase(t) - 0.5) - 1)


def serve_connection(conn, waveform, verbose):
    expected_seq = None
    while True:
        header = read_exact(conn, HEADER.size)
        if header is None:
            return
        magic, version, count, sequence = HEADER.unpack(header)
        if magic != b"TADC" or version != VERSION or \
                not 1 <= count <= MAX_COUNT:
            print(f"invalid request: {magic!r} v{version} count={count}",
                  file=sys.stderr)
            return
        body = read_exact(conn, count * 8)
        if body is None:
            return
        if expected_seq is not None and sequence != expected_seq:
            print(f"warning: sequence {sequence}, expected {expected_seq}",
                  file=sys.stderr)
        expected_seq = (sequence + 1) & 0xffffffff
        times = struct.unpack(f"<{count}Q", body)
        values = [int(round(waveform(t))) for t in times]
        values = [max(-2**31, min(2**31 - 1, v)) for v in values]
        if verbose:
            print(f"seq={sequence} t={times[0]}..{times[-1]} ns "
                  f"v={values[0]}..{values[-1]} uV")
        conn.sendall(HEADER.pack(b"TADR", VERSION, count, sequence) +
                     struct.pack(f"<{count}i", *values))


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("socket",
                   help="Unix socket path to listen on, or tcp:HOST:PORT")
    p.add_argument("--waveform", default="sine",
                   choices=["sine", "square", "sawtooth", "triangle", "dc"])
    p.add_argument("--freq", type=float, default=10000.0,
                   help="signal frequency in Hz (default 10000)")
    p.add_argument("--offset-uv", type=float, default=600000.0,
                   help="DC offset in microvolts (default 600000)")
    p.add_argument("--amplitude-uv", type=float, default=600000.0,
                   help="peak amplitude in microvolts (default 600000)")
    p.add_argument("--phase", type=float, default=0.0,
                   help="initial phase in cycles (default 0)")
    p.add_argument("--once", action="store_true",
                   help="exit after the first connection closes")
    p.add_argument("-v", "--verbose", action="store_true")
    args = p.parse_args()

    waveform = make_waveform(args)
    is_tcp = args.socket.startswith("tcp:")
    if is_tcp:
        host, _, port = args.socket[4:].rpartition(":")
        host = host.strip("[]") or "127.0.0.1"
        family = socket.AF_INET6 if ":" in host else socket.AF_INET
        listener = socket.socket(family, socket.SOCK_STREAM)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        listener.bind((host, int(port)))
    else:
        if os.path.exists(args.socket):
            os.unlink(args.socket)
        listener = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        listener.bind(args.socket)
    listener.listen(1)
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(0))
    print(f"listening on {args.socket}", file=sys.stderr)
    try:
        while True:
            conn, _ = listener.accept()
            if is_tcp:
                conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            with conn:
                serve_connection(conn, waveform, args.verbose)
            if args.once:
                break
    except KeyboardInterrupt:
        pass
    finally:
        listener.close()
        if not is_tcp and os.path.exists(args.socket):
            os.unlink(args.socket)


if __name__ == "__main__":
    main()
