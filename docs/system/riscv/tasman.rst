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
RTL simulation ID (0x5555aaaa); REV_ID is 0 because no revision value was
provided. Clock switching, power management, wakeup, SYSC interrupts and
the SYSC watchdog are not modeled; the watchdog feed has no effect.
The status register reads as zero, as in the RTL read multiplexer.
Unmodeled register effects can be logged with ``-d unimp``.

UART transmission is immediate, with an always-empty transmit FIFO.
Its receive path and detailed timing are not implemented. The flash
controller, SPI, watchdog, RFPLL, secondary UART,
ADCs and GPIO are unimplemented MMIO stubs; accesses can be logged with
``-d unimp``. In particular, firmware requiring those peripherals to
perform operations or change status may not run to completion.

The standard ISA extensions from the Tasman SDK are enabled. The Tasman
RAE model implements scalar add, subtract, multiply, divide, integer/float
conversion, comparison, multiply-accumulate and accumulator load, as well
as VCSR and bank allocation/conflict operations. Floating-point arithmetic
uses SoftFloat and is not bit-exact with the hardware. Scalar rounding
modes 0 through 4 are supported; modes 5 through 7 raise an illegal
instruction when arithmetic is attempted.

Vector operations, reduction, FFT and sine/cosine are not implemented.
These encodings fall through to the existing NICE plugin dispatch; without
a matching handler they raise an illegal-instruction exception. VCSR status
and interrupts do not model an asynchronous accelerator.
