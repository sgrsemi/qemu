# Tasman emulation: build, test and extension guide

The `tasman_emu` machine models one Nuclei N205-based RV32 hart. Its
memory map, boot behavior and current peripheral limitations are described
in [the board documentation](docs/system/riscv/tasman.rst).

## Build performed

The build was performed on macOS with Apple Clang, Ninja, Python 3.14,
GLib and Pixman. It was an out-of-tree, `riscv32-softmmu` build with
TCG and plugins enabled. The paths below can be changed; keep the build
directory separate from the source directory.

```sh
export SRC=<qemu-top>
export BUILD=<path of qemu build>
export PYENV=<path of pyenv>
```

### Dependencies and offline setup

The first configure attempt with `--disable-download` failed because
`keycodemapdb` was absent. The local checkout also lacked `dtc`,
`berkeley-softfloat-3` and `berkeley-testfloat-3`. Matching revisions
were available in the sibling QEMU checkout. Their commit IDs were
checked against the corresponding `.wrap` files before copying:

```sh
git -C "$<third-party libraries>/keycodemapdb" rev-parse HEAD
git -C "$<third-party libraries>/dtc" rev-parse HEAD
git -C "$<third-party libraries>/berkeley-softfloat-3" rev-parse HEAD
git -C "$<third-party libraries>/berkeley-testfloat-3" rev-parse HEAD
cat "$SRC/subprojects/keycodemapdb.wrap" "$SRC/subprojects/dtc.wrap" \
    "$SRC/subprojects/berkeley-softfloat-3.wrap" \
    "$SRC/subprojects/berkeley-testfloat-3.wrap"
```

The revisions must match. Only after confirming that the destination
directories did not exist, these copies were made:

```sh
cp -R "$<third-party libraries>/keycodemapdb" "$SRC/subprojects/keycodemapdb"
cp -R "$<third-party libraries>/dtc" "$SRC/subprojects/dtc"
cp -R "$<third-party libraries>/berkeley-softfloat-3" "$SRC/subprojects/berkeley-softfloat-3"
cp -R "$<third-party libraries>/berkeley-testfloat-3" "$SRC/subprojects/berkeley-testfloat-3"
```

Do not overwrite or remove existing subprojects belonging to someone
else. Alternatively, obtain the revisions specified by the wraps using
the project's normal subproject setup. The temporary copies used for this
build were removed after the original tests. They were restored again for
the RAE instruction build; if they are absent, restore the dependencies
before reconfiguring or rebuilding this checkout.

The first Python environment could not import `distlib.version` from its
vendored pip. Installing `distlib` in the build's generated `pyvenv` did
not persist because configure recreated that environment. A separate
environment was therefore created, and supplied to configure:

```sh
python \
    -m venv --system-site-packages "$PYENV"
"$PYENV/bin/python" -m pip install 'distlib<0.4'
```

`distlib` 0.3.9 was installed. Configure used its bundled Meson 1.2.3.
An intermediate configure also failed to find system `libfdt`: with
downloads disabled, the automatic FDT selection chose the system
library. Selecting the already-copied internal `dtc` fixed that failure.

### Configure and compile

```sh
mkdir -p "$BUILD"
cd "$BUILD"
"$SRC/configure" \
    --target-list=riscv32-softmmu \
    --disable-docs --disable-werror --disable-download \
    --enable-fdt=internal --python="$PYENV/bin/python"
ninja -C "$BUILD" qemu-system-riscv32 \
    tests/qtest/tasman-test tests/qtest/boot-serial-test
```

The linker emitted macOS warnings about `-undefined error` and a
duplicate `-lz`, but the build succeeded. Check registration with:

```sh
"$BUILD/qemu-system-riscv32" -machine help | grep tasman
"$BUILD/qemu-system-riscv32" -cpu help | grep tasman
```

The expected names are `tasman_emu` and `nuclei-tasman`. The board is
enabled by `CONFIG_TASMAN` in
[`configs/devices/riscv32-softmmu/default.mak`](configs/devices/riscv32-softmmu/default.mak);
its build selection is in [`hw/riscv/Kconfig`](hw/riscv/Kconfig) and
[`hw/riscv/meson.build`](hw/riscv/meson.build).

## Tests performed

### Device and CPU tests

```sh
export QTEST_QEMU_BINARY="$BUILD/qemu-system-riscv32"
"$BUILD/tests/qtest/tasman-test"
"$BUILD/tests/qtest/boot-serial-test" -p /riscv32/boot-serial/tasman_emu
```

Both passed. [`tasman-test.c`](tests/qtest/tasman-test.c) checks SRAM and
DLM accesses, UART registers, transmit output, UART-to-ECLIC interrupt
routing, reset, the standard CPU extension properties, and the default
stdio backend. The boot-serial test executes a small RV32 program under
TCG, including a compressed instruction, and expects `T` on UART0.
The tests are selected in [`tests/qtest/meson.build`](tests/qtest/meson.build).
The CPU property test checks advertised configuration; it is not an
instruction-by-instruction ISA compliance suite.

To inspect the TCG CPU's extension string separately:

```sh
printf '%s\n' \
  '{"execute":"qmp_capabilities"}' \
  '{"execute":"query-cpus-fast"}' \
  '{"execute":"qom-get","arguments":{"path":"/machine/harts/harts[0]","property":"ext"}}' \
  '{"execute":"quit"}' |
  "$BUILD/qemu-system-riscv32" -machine tasman_emu -display none \
      -serial none -qmp stdio -S
```

`-serial none` prevents UART's default stdio backend from conflicting
with QMP on stdio. The extension string includes the configured standard
extensions; NICE uses the dispatch mechanism described below rather
than a separate `xxlnice` CPU property.

### Raw and ELF execution on stdout

The following reproduces the manual smoke test without a RISC-V
cross-compiler. It creates a raw image and a 32-bit RISC-V ELF whose
entry point is 16 bytes past its load address. Both programs enable
UART0, use `c.addi` to form `A`, print it and loop. The check runs with
`-display none` and **without** an explicit `-serial` option.

```sh
export QEMU="$BUILD/qemu-system-riscv32"
python3 - <<'PY'
import os
import pathlib
import select
import struct
import subprocess
import tempfile

code = struct.pack("<IIIIHII", 0x400022b7, 0x00100313, 0x0062a423,
                   0x04000313, 0x0305, 0x0062a023, 0x0000006f)
ident = b"\x7fELF\x01\x01\x01" + bytes(9)
ehdr = struct.pack("<16sHHIIIIIHHHHHH", ident, 2, 243, 1, 0x20000010,
                   52, 0, 0, 52, 32, 1, 0, 0, 0)
phdr = struct.pack("<IIIIIIII", 1, 0x100, 0x20000000, 0x20000000,
                   16 + len(code), 16 + len(code), 5, 0x100)

with tempfile.TemporaryDirectory() as tmp:
    root = pathlib.Path(tmp)
    raw = root / "smoke.bin"
    elf = root / "smoke.elf"
    raw.write_bytes(code)
    elf.write_bytes(ehdr + phdr + bytes(0x100 - len(ehdr) - len(phdr))
                    + bytes(16) + code)
    for image in (raw, elf):
        p = subprocess.Popen(
            [os.environ["QEMU"], "-M", "tasman_emu", "-display", "none",
             "-kernel", str(image)],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE)
        output = b""
        try:
            ready, _, _ = select.select([p.stdout], [], [], 5)
            output = os.read(p.stdout.fileno(), 1) if ready else b""
            print(image.name, "stdout:", repr(output))
            if output != b"A":
                raise RuntimeError("expected A on UART0")
        finally:
            p.terminate()
            _, stderr = p.communicate(timeout=5)
            if output != b"A":
                print(stderr.decode(errors="replace"))
PY
```

Both images produced `A`. This tests direct raw boot at flash and ELF
entry-point boot in SRAM, not a complete SDK application. The board also
rejected `-m 1M`, `-smp 2`, and a nonexistent `-kernel` file with
nonzero exit status. An existing `sifive_e` board was separately started
and queried successfully through QMP. The existing SiFive watchdog
qtest did **not** complete within 120 seconds and was stopped; it is
not counted as a pass.

During development, the first real firmware run exposed an instruction
fetch fault when SMPU was disabled. A short `-d in_asm,int -D <log>`
trace identified it; [`cpu_helper.c`](target/riscv/cpu_helper.c) now
returns unrestricted SMPU permissions in that case. The first Tasman
qtest also exposed an ECLIC routing issue, fixed by connecting the
single hart directly. Temporary firmware, trace logs and copied
subprojects were removed after the checks.

## Qt GUI frontend

[`tools/tasman-gui`](tools/tasman-gui/README.md) contains an optional Qt 6
frontend. Start it with:

```sh
python3 -m pip install PySide6
tools/tasman-gui/tasman-gui.py
```

It detects an in-tree `qemu-system-riscv32`, defaults to the `tasman_emu`
machine, loads ELF images with `-kernel`, optionally enables RISC-V
semihosting, and streams UART0 stdio output into a live text view. Built-in
ADC stimulus generation uses the same `TADC`/`TADR` protocol described above
over a loopback TCP socket; an external Unix-socket or TCP endpoint can be
used instead. Core command construction, ELF inspection, the stimulus server
and process streaming have headless unit tests documented in that directory.
A Linux x86_64 executable can be produced with
`tools/tasman-gui/pack-linux-x64.sh` (PyInstaller). The GitLab pipeline's
`package-gui-job` runs that script with `--bundle-qemu`, using the
`qemu-system-riscv32` artifact from `build-job`, and publishes the packaged
executable as an artifact. A Windows 11 x64 build is produced by
cross-compiling QEMU with MinGW in the separate Fedora Windows builder image;
the GUI is packaged there as a portable Python/PySide6 7-Zip self-extracting
executable by `build-windows-cross.sh` and `make-windows-portable.sh`.

## RFPLL model

The RFPLL at `0x40005000` implements the register map and fractional
divider/sawtooth model described in
[the RFPLL documentation](docs/system/riscv/tasman-rfpll.rst).  Its
external-model stream is exercised by the `rfpll-stream` qtest, which
plays the role of the Python consumer and checks the exact 25 ns sample
spacing and divider sequence:

```sh
export QTEST_QEMU_BINARY="$BUILD/qemu-system-riscv32"
"$BUILD/tests/qtest/tasman-test" -p /riscv32/tasman/rfpll-registers
"$BUILD/tests/qtest/tasman-test" -p /riscv32/tasman/rfpll-stream
```

For an interactive capture, start
[`scripts/tasman-rfpll-model.py`](scripts/tasman-rfpll-model.py) first and
point QEMU at it with `-global tasman-rfpll.model=tcp:127.0.0.1:5555`.

## FMCW radar ambience simulator

[`tools/tasman-radar-sim`](tools/tasman-radar-sim/README.md) is an external
Python model of the RF environment around the SoC for FMCW radar detection.
It serves both existing socket interfaces: the RFPLL divisor stream is
integrated into a phase-continuous LO, and the ADC1 stimulus socket receives
mixed IF voltages for moving targets, static clutter and receiver noise on
the QEMU virtual clock.  The model keeps the antenna setup extensible
(1T1R by default) and starts with the RFPLL documentation example (24 GHz,
100 MHz sweep over 256 cycles).  The GUI also has an offline
range/Doppler demonstration; the signal path itself has no third-party
dependencies.  Start it with:

```sh
cd tools/tasman-radar-sim
python3 -m pip install PySide6            # GUI only
./tasman-radar-sim.py                      # GUI
./tasman-radar-sim.py --simulate           # offline detection demo
./tasman-radar-sim.py --headless           # serve TRFP and TADC
```

The headless server prints the exact `-global tasman-rfpll.model=...`,
`-global tasman-rfpll.batch-size=...` and `-global tasman-adc.stimulus=...`
flags to pass to QEMU.  Use `-icount shift=5,align=off,sleep=off` for
repeatable virtual timestamps.  The ADC protocol prefetches up to 64 future
samples, so the simulator predicts the programmed divider sawtooth across
that interval and resynchronises when the authoritative RFPLL batches
arrive; the README explains the timing contract and limitations.  Run the
headless tests with `python3 -m unittest discover -s tools/tasman-radar-sim/tests`
from the QEMU checkout (the optional integration test uses an existing
`qemu-system-riscv32` build).

## Extending NICE instructions

The Tasman CPU currently implements scalar and vector RAE arithmetic,
accumulator operations, reductions, the fixed 32/64/128/256-point FFT,
sine/cosine, VCSR access, bank allocation/conflict checks, and the RAE
FFT-completion interrupt (VCSR INT_STATUS/INT_ENABLE driving ECLIC IRQ26)
in [`nice_helper.c`](target/riscv/nice_helper.c). Its state is reset and
migrated with the CPU. Floating-point arithmetic uses SoftFloat and is an
approximation of the RAE hardware; scalar rounding modes 5--7 are not
implemented and cause an illegal instruction for scalar arithmetic.
For FFTs, the RTL sequencer latency and VCSR STATUS busy bit are modeled
using a 40 MHz virtual timer, and the completion interrupt is raised after
that latency. Overlapping accelerator operations and scratch-bank contents
are not modeled. See
[the board documentation](docs/system/riscv/tasman.rst).

The emulator has two paths:

* Built-in instruction patterns in
  [`insn32.decode`](target/riscv/insn32.decode) are translated by
  [`trans_nice.c.inc`](target/riscv/insn_trans/trans_nice.c.inc) and
  helpers such as [`nice_helper.c`](target/riscv/nice_helper.c).
* Remaining custom opcodes reach the last decoder in
  [`translate.c`](target/riscv/translate.c), then `helper_nice` in
  [`op_helper.c`](target/riscv/op_helper.c). On Tasman, implemented RAE
  encodings are handled there before registered plugin handlers. Other
  encodings reach the plugin dispatch; if none handles an instruction,
  it traps as illegal.

For a host-library implementation, use
[`contrib/plugins/nice.c`](contrib/plugins/nice.c) and the table API in
[`include/qemu/nice_api.h`](include/qemu/nice_api.h). The following is
an illustrative custom-1 encoding, **not** a claim about a Tasman
hardware instruction:

```c
#include "nice_api.h"

static uint64_t example_add(uint64_t a, uint64_t b)
{
    return (uint32_t)(a + b);
}

nice_def_t nice_defs[] = {
    { .opcode_type = 0x2b, .funct7 = 0, .rs1_enc = CI_ANY,
      .rs2_enc = CI_ANY, .funct3 = 7, .fn = (void *)example_add,
      .call_type = CI_CALL_INT },
    { .opcode_type = CI_TABLE_END },
};
```

Save it as `example_nice.c`, then, on the tested macOS build:

```sh
make -C "$BUILD/contrib/plugins" libnice.so
cc -O2 -shared -fPIC -I "$SRC/include/qemu" example_nice.c -o libexample_nice.so
"$BUILD/qemu-system-riscv32" -M tasman_emu -display none \
    -plugin "$BUILD/contrib/plugins/libnice.so,lib=$PWD/libexample_nice.so,verbose=on" \
    -kernel firmware-with-custom-instruction.elf
```

The plugin and example handler were built and tested separately with
a raw guest instruction using opcode `0x2b`, `funct7=0`, `funct3=7`
and operands 40 and 25; the guest printed `A`. The instruction can be
expressed by a compatible assembler as
`.insn r 0x2b, 7, 0, t1, a0, a1`. Use actual hardware encodings and
semantics when implementing Tasman instructions. `nice_defs` must be
exported and terminated with `CI_TABLE_END`; `funct3` encodes
`xd/xs1/xs2`. Handler signatures, matching, pair-register behavior
and other call types are documented in the API header. The Tasman
CPU has no F or V extension, so floating-point and vector handlers
cannot be assumed usable on this machine.

Built-in decoders run before plugin dispatch and cannot be overridden
by the plugin. For instructions requiring architectural state, memory
accesses, exceptions or behavior not expressible through this plugin
API, implement and test the decoder/translator/helper in QEMU instead.
Avoid overlapping patterns; test valid operands, boundaries, reset and
illegal/unhandled encodings. The plugin API also permits a custom
callback via `qemu_plugin_register_nice_handler()` in
[`qemu-plugin.h`](include/qemu/qemu-plugin.h).

## Extending peripheral models

[`tasman.c`](hw/riscv/tasman.c) contains the memory map, `tasman_uart`
and the table of unimplemented MMIO devices. Use the SDK register
headers, drivers and board memory description as the reference; confirm
reset values, access widths, side effects and interrupt assignments
against the hardware specification when available.

1. Select one stub (FMC, SPI, WDT, RFPLL, UARTX0 or
   GPIO); run firmware with `-d unimp` to identify accesses.
2. Implement a QOM `SysBusDevice` with a `MemoryRegionOps` read/write
   interface, explicit reset state and the correct region size and byte
   order. Use the existing UART model as a starting point, but do not
   assume its stubbed behavior is hardware-accurate.
3. If the device is moved to its own file, add it to the appropriate
   Meson source set and select its Kconfig dependency. Replace only its
   `create_unimplemented_device()` entry in `tasman_machine_init()`:
   realize the device, map its MMIO range and connect its documented
   interrupt to the ECLIC. Do not leave overlapping stub and real regions.
4. Model state transitions, timers, FIFOs or backends as required;
   include reset and migration state where applicable. UART RX, timing
   and precise interrupt semantics are currently incomplete.
5. Add focused qtests for register reads/writes, invalid access sizes,
   reset and interrupt behavior, plus a guest boot test where useful.
   Rebuild and rerun the targeted tests above.

Update the board documentation as capabilities are completed. A zero
returned by an unimplemented stub is not evidence that the hardware
would behave that way.
