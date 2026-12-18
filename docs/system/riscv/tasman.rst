Tasman emulation board (``tasman_emu``)
=======================================

The ``tasman_emu`` machine models a single Nuclei N205-based RV32 SoC.
It provides 16 KiB boot ROM at 0, 32 KiB flash at 0x08000000,
256 KiB SRAM at 0x20000000 and 8 KiB DLM at 0x90000000.
The Nuclei ECLIC, system timer and internal-region information registers
are available at 0x18020000, 0x18030000 and 0x18000000 respectively.

UART0 at 0x40002000 is attached to QEMU's first serial backend, which
defaults to standard input/output on this machine. For example::

  qemu-system-riscv32 -M tasman_emu -display none -kernel firmware.elf

The usual ``-serial`` option can redirect or disable the backend.

ELF images are loaded at their segment addresses and execution starts at
their entry point; raw images are loaded and started at the flash base.
``-bios`` can be used instead of ``-kernel``. With no image, the CPU
starts at the empty boot ROM. Flash contents are not persistent.

The system controller at 0x40000000 implements 32-bit register read/write
and reset values, including the clock-switch toggle bits. CHIP_ID is the
RTL simulation ID (0x5555aaaa); REV_ID is 1700.
Clock switching, power management, wakeup, SYSC interrupts and
the SYSC watchdog are not modeled; the watchdog feed has no effect.
The status register reads as zero, as in the RTL read multiplexer.
Unmodeled register effects can be logged with ``-d unimp``.
The CPU cycle counter advances at a fixed 40 MHz against QEMU virtual time.
This is not cycle-accurate, and clock switching does not change this rate.

UART transmission is immediate, with an always-empty transmit FIFO.
Its receive path and detailed timing are not implemented. The flash
controller, SPI, watchdog, secondary UART and GPIO are
unimplemented MMIO stubs; accesses can be logged with ``-d unimp``.
ADC1 at 0x43000000 and ADC2 at 0x43001000 provide 32-bit register
interfaces for control, channel DMA configuration, status and analog
configuration. The control register resets to 0x20; other implemented
registers reset to zero. Without a stimulus backend, data and status
remain zero. ADC2 remains a register-only stub, as it is unconnected in
the board RTL.

The ADC register offsets and fields are:

* 0x000 SR: EOC [0] (read-only).
* 0x004 CR: EN [0], CONT [1], BUF [2], DMA_PAUSE [3], CHNL [4],
  SEXT [5], DMA_EN [6], IE [7], SMP [10:8], SMPCNT [19:11],
  DIV [31:20].
* 0x008 DR: ADC_OUT [15:0], DV [16] (read-only).
* 0x020/0x024 CH0_TRFL/TRFT: frame leading/trailing [31:0].
* 0x028 CH0_TRCLT: chirp leading [15:0], trailing [31:16].
* 0x02c CH0_TRCFG: number of chirps [15:0], frame delay [31:16].
* 0x030 CH0_DST_BASE: destination row [15:0].
* 0x034 CH0_DST_INCR: sample increment [15:0], chirp increment [31:16].
* 0x038 CH0_DST_INCRX: chirp increments [9:0], [19:10], [29:20].
* 0x03c CH0_STATUS: transfer done [0], error [1], last chirp [2],
  last completed base row [28:16]. Bits 0 and 1 are write-one-to-clear.
* 0xf00 TRIM0: SAR delay [2:0], reference buffer enable [3] and trim [7:4].
* 0xf04 ABCR: comparator input [4:0], enable [5], direction [6],
  HPF enable [7], frequency [9:8] and gain [10], LPF enable [11],
  PGA enable [12] and gain [14:13], test buffer select [18:16],
  chop [19] and enable [20], D2S select [21].

Writable configuration registers retain all 32 bits, including reserved
bits, as in the RTL write masks. Reserved offsets read zero and ignore
writes. The previous generic storage model is not migration-compatible.

ADC stimulus and DMA
--------------------

ADC1 can obtain voltages from an external process listening on a Unix
stream socket, or on TCP when the property value is ``tcp:HOST:PORT``
(for example ``tcp:127.0.0.1:5555`` or ``tcp:[::1]:5555``). Any other value
is a Unix socket path. Start the listener first and run, for example::

  qemu-system-riscv32 -M tasman_emu -kernel adc_test.elf \
    -icount shift=5,align=off,sleep=off \
    -global tasman-adc.stimulus=/tmp/tasman-adc.sock

The ADC clock defaults to 40 MHz and the reference to 1.2 V. Override
them using ``-global tasman-adc.clock-hz=40000000`` and
``-global tasman-adc.vref-uv=1200000``. The reference is in microvolts;
both values must be nonzero, and the clock cannot exceed 1 GHz. Changing
the ADC clock does not change the CPU cycle counter.

The version 1 protocol is a request/reply byte stream. All integers are
little-endian; there is no padding. QEMU sends:

* Four ASCII bytes ``TADC``, followed by three 32-bit unsigned integers:
  version (1), count (1 through 64), and sequence number.
* ``count`` unsigned 64-bit timestamps in nanoseconds on the QEMU virtual
  clock, in strictly increasing order.

The peer replies with four ASCII bytes ``TADR``, followed by the same
version, count and sequence number as 32-bit unsigned integers, then
``count`` signed 32-bit voltages in microvolts, in timestamp order. Stream
reads and writes may be fragmented. There is one outstanding request; the
sequence number starts at zero and wraps at 32 bits. The peer must return
all values for that request before waiting for another request. Timestamps
may include future samples, so a peer must be able to predict or buffer
its waveform over the requested interval. QEMU may discard prefetched
values after a configuration change; a peer should provide consistent
voltages when a timestamp is requested again.

QEMU waits for the complete reply before completing the first sample in
the batch. Connection, each request write and each response read have a
five-second host timeout. The main loop is blocked while waiting, so the
peer must not depend on QMP requests being processed during the exchange.
A disconnect, timeout, malformed reply or failed connection reports an error
and stops the VM in ``io-error``; no substitute samples are generated.
Reset closes the socket, discards buffered data and resets the sequence
number. After an error, reset the VM and issue QMP ``cont`` to resume; the peer must
accept a new connection. A normal VM pause retains the connection and
buffered data. Migration is blocked while the stimulus is configured.
Use ``-icount`` for reproducible instruction-driven virtual timestamps;
normal TCG timing depends on host scheduling, and neither mode is
cycle-accurate.

The ideal conversion clips voltages at zero and the reference and maps
intermediate values to ``floor(voltage * 4096 / reference)``. Buffered
continuous mode has an eight-entry FIFO. With sign conversion enabled,
DMA subtracts 2048 from each 12-bit code; pairs are converted to
single-precision real values with zero imaginary components and written
to RAE vector rows in SRAM. Channel 0 completion and error status drive
ECLIC interrupt 24. Frame/chirp delays and row increments are modeled in
ADC clock cycles, with sample times aligned to the ADC sampling period.
Changes to CR other than interrupt enable and DMA pause restart the
sampling schedule. FIFO overflow is reported as a DMA status error.
If a completed DMA chirp has undrained, missing or an odd number of
samples, an error is reported and sampling stops until the control
configuration is changed. The DMA and interrupt timing are not
cycle-exact; RAE arbitration and overlapping accelerator operations are
not modeled. The ADC EOC status remains zero.

The RFPLL at 0x40005000 implements the register map, fractional divider
and sawtooth ramp generator described in :doc:`tasman-rfpll`.  While the
PLL is enabled it can stream one divider value per 40 MHz reference cycle
to an external frequency model over a Unix or TCP socket.  Without a
model endpoint the registers remain usable but no sample timer runs.

The standard ISA extensions from the Tasman SDK are enabled, together
with the custom ``xnice`` extension that advertises the RAE NICE
accelerator. The Tasman
RAE model implements scalar add, subtract, multiply, divide, integer/float
conversion, comparison, multiply-accumulate and accumulator load, as well
as VCSR and bank allocation/conflict operations. Floating-point arithmetic
uses SoftFloat and is not bit-exact with the hardware. Scalar rounding
modes 0 through 4 are supported; modes 5 through 7 raise an illegal
instruction when arithmetic is attempted.

The RAE also supports forward, unscaled 32-, 64-, 128- and 256-point FFTs
with no window, Hann or Hamming window, when the second source equals the
destination and the first source is in another bank. The VFFF instruction is
non-blocking: it starts the transform and returns immediately, and the
result is written to the destination bank when the transform completes.
Scratch-bank contents are not modeled. The transform uses the RTL's
length-dependent 1024-point window ROM indexing, not a conventional window
for each length. Host floating-point arithmetic is not bit-exact with the
hardware.

The FFT sequencer latency is derived from the RTL state machine. For an
N = 2^m point transform (m = 5 through 8), the number of 40 MHz core cycles
from latching the VFFF request until the sequencer reports idle is::

  2*N + (3/2)*m*N + 2*(m + 1)*10

The final term models the RTL ``TURNAROUND_CYCLE`` of 10 cycles around the
``SHPE``, ``BUTT``, ``TWDL`` and ``BREV`` states. This gives 424 cycles
(10.6 us) for 32 points, 844 (21.1 us) for 64, 1760 (44.0 us) for 128 and
3764 (94.1 us) for 256 points. VCSR STATUS (index 1) bit 0 reads as one
while the transform is pending and returns to zero when it completes. The
delay uses QEMU's virtual clock, so reproducible latency requires
``-icount``; the guest mcycle counter advances at the same 40 MHz rate.
Issuing another VFFF while a transform is pending leaves the active
transform unchanged instead of starting a second one.

The RAE FFT-completion interrupt mechanism from the RTL is modeled: VCSR
INT_STATUS (index 10, bit 0 = sequencer computation complete) is set on the
rising edge of the sequencer idle signal, one 40 MHz cycle after the busy
bit clears, and is write-one-to-clear. VCSR INT_ENABLE (index 11, bit 0)
masks the level-sensitive ``rae_irq`` line connected to ECLIC source 26.
Writing INT_STATUS or INT_ENABLE updates the ECLIC input immediately, so a
guest handler can acknowledge the source with a W1C write and release IRQ26.

Other vector operations and fixed-function modes are not implemented.
Those encodings fall through to the existing NICE plugin dispatch; without
a matching handler they raise an illegal-instruction exception.
Overlapping accelerator operations remain unmodeled.

Qt frontend
-----------

An optional Qt 6 frontend is available in ``tools/tasman-gui``. It runs
``qemu-system-riscv32`` with the ``tasman_emu`` machine, loads an ELF image,
can enable RISC-V semihosting, and displays UART0 output continuously. It
also embeds the ADC1 external-stimulus server described above and can serve
sine, square, sawtooth, triangle or DC waveforms, with deterministic noise,
over a loopback TCP socket. See ``tools/tasman-gui/README.md`` for
installation and usage. A Linux x86_64 executable can be built with
``tools/tasman-gui/pack-linux-x64.sh``; the GitLab pipeline also bundles the
``qemu-system-riscv32`` built in its build stage into that executable. The
Windows 11 build uses a separate Fedora Linux builder image: QEMU is
cross-compiled with MinGW, and the GUI is shipped as a portable
Python/PySide6 7-Zip self-extracting executable built by
``tools/tasman-gui/build-windows-cross.sh`` and
``tools/tasman-gui/make-windows-portable.sh``.

The frontend is a host-side development tool and is not required to build or
run the emulator. It uses PySide6 (or PyQt6) and does not modify QEMU's
machine model.
