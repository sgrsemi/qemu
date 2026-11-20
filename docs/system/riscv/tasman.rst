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

UART transmission is immediate, with an always-empty transmit FIFO.
Its receive path and detailed timing are not implemented. The system
controller, flash controller, SPI, watchdog, RFPLL, secondary UART,
ADCs and GPIO are unimplemented MMIO stubs; accesses can be logged with
``-d unimp``. In particular, firmware requiring those peripherals to
perform operations or change status may not run to completion.

The standard ISA extensions from the Tasman SDK are enabled. Nuclei
NICE instructions use the existing QEMU NICE implementation and plugin
dispatch; custom instructions without a matching implementation or
plugin raise an illegal-instruction exception.
