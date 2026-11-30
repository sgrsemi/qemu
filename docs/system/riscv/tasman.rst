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
controller, SPI, watchdog, RFPLL, secondary UART and GPIO are
unimplemented MMIO stubs; accesses can be logged with ``-d unimp``.
ADC1 at 0x43000000 and ADC2 at 0x43001000 provide 32-bit register
interfaces for control, channel DMA configuration, status and analog
configuration. The control register resets to 0x20; other implemented
registers reset to zero. Status and data remain zero because conversion,
sampling, DMA, timing and interrupts are not modeled. Status writes
clear the DMA completion and error bits, and writes to the status or data
register cannot generate samples.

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

The standard ISA extensions from the Tasman SDK are enabled. The Tasman
RAE model implements scalar add, subtract, multiply, divide, integer/float
conversion, comparison, multiply-accumulate and accumulator load, as well
as VCSR and bank allocation/conflict operations. Floating-point arithmetic
uses SoftFloat and is not bit-exact with the hardware. Scalar rounding
modes 0 through 4 are supported; modes 5 through 7 raise an illegal
instruction when arithmetic is attempted.

The RAE also supports forward, unscaled 32-, 64-, 128- and 256-point FFTs
with Hann window, when the second source equals the destination and the
first source is in another bank. The transform reads and writes the
destination bank synchronously; scratch-bank contents, accelerator timing
and FFT interrupts are not modeled. It uses the RTL's length-dependent
1024-point Hann ROM indexing, not a conventional Hann window for each
length. Host floating-point arithmetic is not bit-exact with the hardware.

Other vector operations, reduction, FFT modes and sine/cosine are not implemented.
These encodings fall through to the existing NICE plugin dispatch; without
a matching handler they raise an illegal-instruction exception. VCSR status
and interrupts do not model an asynchronous accelerator.
