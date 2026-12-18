#!/usr/bin/env python3
"""Reference external model for the Tasman RFPLL divisor stream.

QEMU's ``tasman-rfpll`` device connects to this program and, while the PLL
is enabled, sends one fractional-divider sample per 40 MHz reference cycle.
This program turns that sequence into the synthesized RF frequency
(``f_out = divider * f_ref``), integrates the phase and optionally writes a
CSV trace.  It acknowledges every batch before QEMU continues, so the
divisor stream and the model stay in lockstep.

Protocol version 1 (all integers little-endian):
  request: "TRFP", u32 version, u32 count (1-1024), u32 sequence,
           count * { u64 timestamp_ns, i64 divider_q25 }
  reply:   "TRFA", u32 version, u32 count, u32 sequence

``divider_q25`` is the complete divider in units of 2^-25, i.e.
``(INT_VALUE << 25) + FRAC_VALUE + ramp_step * DEVIATION0_WORD``.
The synthesized frequency is ``divider_q25 * f_ref / 2**25``.

Start this program before QEMU and point the device at it with, for example::

    scripts/tasman-rfpll-model.py tcp:127.0.0.1:5555 --csv rf.csv
    qemu-system-riscv32 -M tasman_emu ... \
        -global tasman-rfpll.model=tcp:127.0.0.1:5555

With ``--samples N`` the model consumes exactly N samples and then closes
the connection; QEMU reports an I/O error and stops, which is useful for a
short capture.
"""

import argparse
import math
import os
import signal
import socket
import struct
import sys

VERSION = 1
MAX_COUNT = 1024
HEADER = struct.Struct("<4sIII")
ACK = struct.Struct("<4sIII")
RECORD = struct.Struct("<Qq")
Q25 = 1 << 25


def read_exact(conn, length):
    data = bytearray()
    while len(data) < length:
        part = conn.recv(length - len(data))
        if not part:
            return None
        data += part
    return bytes(data)


def expected_divider(args, index):
    base = (args.check_int << 25) + args.check_frac
    if args.check_steps and index is not None:
        base += (index % args.check_steps) * args.check_dev
    return base


def serve_connection(conn, args, csv_file, stats):
    expected_seq = None
    first_t = None
    last_t = None
    last_freq = None
    phase = 0.0
    check_error = None

    while True:
        header = read_exact(conn, HEADER.size)
        if header is None:
            break
        magic, version, count, sequence = HEADER.unpack(header)
        if magic != b"TRFP" or version != VERSION or \
                not 1 <= count <= MAX_COUNT:
            print(f"invalid request: {magic!r} v{version} count={count}",
                  file=sys.stderr)
            return False
        body = read_exact(conn, count * RECORD.size)
        if body is None:
            break
        if expected_seq is not None and sequence != expected_seq:
            print(f"warning: sequence {sequence}, expected {expected_seq}",
                  file=sys.stderr)
        expected_seq = (sequence + 1) & 0xffffffff

        for n in range(count):
            t_ns, divider_q25 = RECORD.unpack_from(body, n * RECORD.size)
            divider = divider_q25 / Q25
            freq = divider * args.fref
            if last_t is not None:
                phase += last_freq * (t_ns - last_t) * 1e-9
            last_t = t_ns
            last_freq = freq
            if first_t is None:
                first_t = t_ns
            if stats["samples"] == 0:
                stats["first_divider"] = divider
                stats["min_divider"] = divider
                stats["max_divider"] = divider
                stats["min_freq"] = freq
                stats["max_freq"] = freq
            else:
                if divider < stats["min_divider"]:
                    stats["min_divider"] = divider
                if divider > stats["max_divider"]:
                    stats["max_divider"] = divider
                if freq < stats["min_freq"]:
                    stats["min_freq"] = freq
                if freq > stats["max_freq"]:
                    stats["max_freq"] = freq
                if freq < stats["last_freq"]:
                    stats["wraps"] += 1
            stats["last_divider"] = divider
            stats["last_freq"] = freq
            stats["last_t"] = t_ns

            if args.check_int is not None:
                expected = expected_divider(args, stats["samples"])
                if divider_q25 != expected and check_error is None:
                    check_error = (
                        f"sample {stats['samples']} at {t_ns} ns: "
                        f"divider_q25 {divider_q25} != {expected}")
            if csv_file is not None:
                csv_file.write(f"{t_ns},{divider:.12f},{freq:.6f},"
                               f"{phase:.9f}\n")
            stats["samples"] += 1
            if args.verbose:
                print(f"seq={sequence} t={t_ns} ns d={divider:.9f} "
                      f"f={freq / 1e6:.6f} MHz")

        conn.sendall(ACK.pack(b"TRFA", VERSION, count, sequence))
        if args.samples and stats["samples"] >= args.samples:
            print(f"captured {stats['samples']} samples, closing",
                  file=sys.stderr)
            break

    stats["first_t"] = first_t
    stats["last_t_seen"] = last_t
    if check_error is not None:
        print(f"check failed: {check_error}", file=sys.stderr)
        return False
    return True


def print_summary(args, stats):
    if not stats["samples"]:
        print("no samples received", file=sys.stderr)
        return
    duration = (stats["last_t"] - stats["first_t"]) * 1e-9
    print(f"samples      : {stats['samples']}")
    print(f"time         : {stats['first_t']} .. {stats['last_t']} ns "
          f"({duration * 1e6:.3f} us)")
    print(f"divider      : {stats['min_divider']:.9f} .. "
          f"{stats['max_divider']:.9f}")
    print(f"frequency    : {stats['min_freq'] / 1e6:.6f} .. "
          f"{stats['max_freq'] / 1e6:.6f} MHz")
    print(f"sawtooth wraps: {stats['wraps']}")
    if args.check_int is not None:
        print("divider check : PASS")


def main():
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("socket",
                   help="Unix socket path to listen on, or tcp:HOST:PORT")
    p.add_argument("--fref", type=float, default=40e6,
                   help="reference frequency in Hz (default 40 MHz)")
    p.add_argument("--csv", metavar="PATH",
                   help="write time_ns,divider,freq_hz,phase_cycles to PATH")
    p.add_argument("--samples", type=int, default=0,
                   help="stop after this many samples (default: run until "
                        "QEMU closes the connection)")
    p.add_argument("--check-int", type=int,
                   help="expected INT_VALUE; enables divisor checking")
    p.add_argument("--check-frac", type=int, default=0,
                   help="expected FRAC_VALUE (default 0)")
    p.add_argument("--check-dev", type=int, default=0,
                   help="expected DEVIATION0_WORD (default 0)")
    p.add_argument("--check-steps", type=int, default=0,
                   help="expected STEP0_WORD; 0 means no ramp")
    p.add_argument("--once", action="store_true",
                   help="exit after the first connection closes")
    p.add_argument("-v", "--verbose", action="store_true")
    args = p.parse_args()

    if args.samples < 0:
        p.error("--samples must not be negative")

    stats = {
        "samples": 0, "wraps": 0,
        "first_divider": 0.0, "last_divider": 0.0,
        "min_divider": 0.0, "max_divider": 0.0,
        "min_freq": 0.0, "max_freq": 0.0, "last_freq": 0.0,
        "first_t": None, "last_t": None, "last_t_seen": None,
    }
    csv_file = None
    if args.csv:
        csv_file = open(args.csv, "w", encoding="utf-8")
        csv_file.write("time_ns,divider,freq_hz,phase_cycles\n")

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

    ok = True
    try:
        while True:
            conn, _ = listener.accept()
            if is_tcp:
                conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            with conn:
                ok = serve_connection(conn, args, csv_file, stats)
            if args.once or args.samples or not ok:
                break
    except KeyboardInterrupt:
        pass
    finally:
        listener.close()
        if csv_file is not None:
            csv_file.close()
        if not is_tcp and os.path.exists(args.socket):
            os.unlink(args.socket)
    print_summary(args, stats)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
