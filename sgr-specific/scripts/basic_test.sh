export QEMU="qemu-system-riscv32"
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

