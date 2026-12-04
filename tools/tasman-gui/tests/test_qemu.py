# SPDX-License-Identifier: GPL-2.0-or-later
"""Tests for QEMU discovery, command building, ELF inspection and streaming."""

from __future__ import annotations

import os
import stat
import struct
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

TOOL_DIR = Path(__file__).resolve().parents[1]
if str(TOOL_DIR) not in sys.path:
    sys.path.insert(0, str(TOOL_DIR))

from tasman_gui import qemu  # noqa: E402
from tasman_gui.qemu import (  # noqa: E402
    QemuConfig,
    QemuError,
    QemuProcess,
    SemihostingConfig,
    find_default_qemu,
    inspect_image,
    parse_extra_args,
    resolve_qemu_executable,
)


def write_elf(path: Path, *, e_type: int = 2, e_machine: int = 243,
              elf_class: int = 1, data_encoding: int = 1) -> Path:
    """Create a minimal RISC-V ELF header for inspection tests."""

    code = struct.pack(
        "<IIIIHII",
        0x400022B7,
        0x00100313,
        0x0062A423,
        0x04000313,
        0x0305,
        0x0062A023,
        0x0000006F,
    )
    ident = b"\x7fELF" + bytes([elf_class, data_encoding, 1]) + bytes(9)
    ehdr = struct.pack(
        "<16sHHIIIIIHHHHHH",
        ident,
        e_type,
        e_machine,
        1,
        0x20000010,
        52,
        0,
        0,
        52,
        32,
        1,
        0,
        0,
        0,
    )
    phdr = struct.pack(
        "<IIIIIIII",
        1,
        0x100,
        0x20000000,
        0x20000000,
        16 + len(code),
        16 + len(code),
        5,
        0x100,
    )
    path.write_bytes(
        ehdr
        + phdr
        + bytes(0x100 - len(ehdr) - len(phdr))
        + bytes(16)
        + code
    )
    return path


def make_executable(path: Path, content: str = "#!/bin/sh\nexit 0\n") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content)
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


class ElfInspectionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_valid_riscv_elf(self) -> None:
        path = write_elf(self.root / "good.elf")
        info = inspect_image(path)
        self.assertIsNotNone(info)
        assert info is not None
        self.assertEqual(info.machine, 243)
        self.assertEqual(info.entry, 0x20000010)
        self.assertIn("RV32", info.describe())

    def test_raw_image_is_not_elf(self) -> None:
        path = self.root / "image.bin"
        path.write_bytes(b"\x01\x02\x03\x04")
        self.assertIsNone(inspect_image(path))

    def test_missing_image_raises(self) -> None:
        with self.assertRaises(qemu.ElfError):
            inspect_image(self.root / "missing.elf")

    def test_truncated_elf_raises(self) -> None:
        path = self.root / "truncated.elf"
        path.write_bytes(b"\x7fELF\x01\x01\x01")
        with self.assertRaises(qemu.ElfError):
            inspect_image(path)

    def test_64_bit_elf_rejected(self) -> None:
        path = write_elf(self.root / "rv64.elf", elf_class=2)
        with self.assertRaises(qemu.ElfError) as ctx:
            inspect_image(path)
        self.assertIn("32-bit", str(ctx.exception))

    def test_big_endian_rejected(self) -> None:
        path = write_elf(self.root / "be.elf", data_encoding=2)
        with self.assertRaises(qemu.ElfError):
            inspect_image(path)

    def test_wrong_machine_rejected(self) -> None:
        path = write_elf(self.root / "arm.elf", e_machine=40)
        with self.assertRaises(qemu.ElfError) as ctx:
            inspect_image(path)
        self.assertIn("RISC-V", str(ctx.exception))

    def test_relocatable_elf_rejected(self) -> None:
        path = write_elf(self.root / "rel.elf", e_type=1)
        with self.assertRaises(qemu.ElfError):
            inspect_image(path)


class DiscoveryTests(unittest.TestCase):
    def test_resolve_absolute_python(self) -> None:
        resolved = resolve_qemu_executable(sys.executable)
        self.assertIsNotNone(resolved)
        assert resolved is not None
        self.assertTrue(Path(resolved).is_file())

    def test_resolve_bare_name_from_path(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            executable = make_executable(root / "my-qemu")
            with mock.patch.dict(
                os.environ,
                {"PATH": str(root) + os.pathsep + os.environ.get("PATH", "")},
            ):
                resolved = resolve_qemu_executable("my-qemu")
            self.assertEqual(Path(resolved or ""), executable.resolve())

    def test_resolve_missing_returns_none(self) -> None:
        self.assertIsNone(resolve_qemu_executable("/no/such/qemu-binary"))
        self.assertIsNone(resolve_qemu_executable(""))

    def test_find_default_in_build_directory(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = make_executable(root / "build-linux" / "qemu-system-riscv32")
            found = find_default_qemu(repo_root=root, env={})
            self.assertEqual(Path(found or ""), target.resolve())

    def test_tasman_qemu_override(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            override = make_executable(root / "custom-qemu")
            found = find_default_qemu(
                repo_root=root, env={"TASMAN_QEMU": str(override)}
            )
            self.assertEqual(Path(found or ""), override.resolve())

    def test_bad_override_falls_back(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = make_executable(root / "build" / "qemu-system-riscv32")
            found = find_default_qemu(
                repo_root=root, env={"TASMAN_QEMU": str(root / "missing")}
            )
            self.assertEqual(Path(found or ""), target.resolve())

    def test_skips_incompatible_build_format(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bad = root / "build-linux" / "qemu-system-riscv32"
            bad.parent.mkdir(parents=True, exist_ok=True)
            bad.write_bytes(b"\xfe\xed\xfa\xcf" + bytes(60))
            bad.chmod(bad.stat().st_mode | stat.S_IXUSR)
            good = make_executable(root / "build" / "qemu-system-riscv32")
            found = find_default_qemu(repo_root=root, env={})
            self.assertEqual(Path(found or ""), good.resolve())

    def test_finds_qemu_near_packaged_executable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            exe_dir = root / "dist"
            exe_dir.mkdir()
            fake_exe = exe_dir / "tasman-gui"
            fake_exe.write_text("")
            target = make_executable(root / "build-linux" / "qemu-system-riscv32")
            with mock.patch.object(qemu.sys, "executable", str(fake_exe)), \
                    mock.patch.object(
                        qemu, "_repo_root", return_value=root / "missing"
                    ), \
                    mock.patch.object(
                        qemu.Path, "cwd", return_value=root / "cwd"
                    ):
                found = find_default_qemu(env={})
            self.assertEqual(Path(found or ""), target.resolve())

    def test_finds_qemu_up_from_nested_packaged_executable(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            exe_dir = root / "tools" / "tasman-gui" / "dist" / "tasman-gui"
            exe_dir.mkdir(parents=True)
            fake_exe = exe_dir / "tasman-gui"
            fake_exe.write_text("")
            target = make_executable(root / "build-linux" / "qemu-system-riscv32")
            with mock.patch.object(qemu.sys, "executable", str(fake_exe)), \
                    mock.patch.object(
                        qemu, "_repo_root", return_value=root / "missing"
                    ), \
                    mock.patch.object(
                        qemu.Path, "cwd", return_value=root / "cwd"
                    ):
                found = find_default_qemu(env={})
            self.assertEqual(Path(found or ""), target.resolve())

    def test_finds_bundled_qemu_first(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bundle = Path(tmp) / "bundle"
            target = make_executable(
                bundle / "qemu" / qemu.QEMU_BASENAME
            )
            with mock.patch.object(qemu.sys, "frozen", True, create=True), \
                    mock.patch.object(
                        qemu.sys, "_MEIPASS", str(bundle), create=True
                    ), \
                    mock.patch.object(
                        qemu.sys, "executable", str(bundle / "tasman-gui")
                    ):
                found = find_default_qemu(env={})
            self.assertEqual(Path(found or ""), target.resolve())

    @unittest.skipIf(os.name == "nt", "POSIX executable permissions only")
    def test_bundled_qemu_gets_executable_bit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bundle = Path(tmp) / "bundle"
            target = bundle / "qemu" / qemu.QEMU_BASENAME
            target.parent.mkdir(parents=True)
            target.write_text("#!/bin/sh\nexit 0\n")
            target.chmod(0o644)
            self.assertFalse(os.access(target, os.X_OK))
            with mock.patch.object(qemu.sys, "frozen", True, create=True), \
                    mock.patch.object(
                        qemu.sys, "_MEIPASS", str(bundle), create=True
                    ), \
                    mock.patch.object(
                        qemu.sys, "executable", str(bundle / "tasman-gui")
                    ):
                found = find_default_qemu(env={})
            self.assertEqual(Path(found or ""), target.resolve())
            self.assertTrue(os.access(target, os.X_OK))

    def test_env_override_beats_bundled_qemu(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bundle = root / "bundle"
            make_executable(bundle / "qemu" / qemu.QEMU_BASENAME)
            override = make_executable(root / "custom-qemu")
            with mock.patch.object(qemu.sys, "frozen", True, create=True), \
                    mock.patch.object(
                        qemu.sys, "_MEIPASS", str(bundle), create=True
                    ), \
                    mock.patch.object(
                        qemu.sys, "executable", str(bundle / "tasman-gui")
                    ):
                found = find_default_qemu(
                    env={"TASMAN_QEMU": str(override)}
                )
            self.assertEqual(Path(found or ""), override.resolve())

    def test_finds_portable_qemu_near_python(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            python_dir = root / "python"
            python_dir.mkdir()
            fake_python = make_executable(python_dir / "pythonw.exe")
            target = make_executable(
                root / "qemu" / "qemu-system-riscv32.exe"
            )
            with mock.patch.object(
                qemu.sys, "executable", str(fake_python)
            ):
                found = qemu.find_bundled_qemu()
            self.assertEqual(Path(found or ""), target.resolve())

    def test_path_lookup_when_no_build(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = make_executable(root / "qemu-system-riscv32")
            with mock.patch.dict(
                os.environ,
                {"PATH": str(root) + os.pathsep + os.environ.get("PATH", "")},
            ):
                found = find_default_qemu(repo_root=root / "empty", env={})
            self.assertEqual(Path(found or ""), target.resolve())


class CommandTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.elf = write_elf(self.root / "test.elf")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def make_config(self, **kwargs) -> QemuConfig:
        values = dict(
            executable=sys.executable,
            machine="tasman_emu",
            kernel=str(self.elf),
        )
        values.update(kwargs)
        return QemuConfig(**values)

    def test_default_command(self) -> None:
        config = self.make_config()
        self.assertEqual(config.validate(), [])
        self.assertEqual(
            config.build_command(),
            [
                sys.executable,
                "-M",
                "tasman_emu",
                "-display",
                "none",
                "-monitor",
                "none",
                "-serial",
                "stdio",
                "-kernel",
                str(self.elf),
            ],
        )

    def test_semihosting_enabled(self) -> None:
        config = self.make_config(
            semihosting=SemihostingConfig(
                enabled=True, target="gdb", args=("hello world", "x")
            )
        )
        command = config.build_command()
        self.assertIn(
            "enable=on,target=gdb,arg=hello world,arg=x", command
        )
        self.assertEqual(
            command[command.index("-semihosting-config") - 1], str(self.elf)
        )

    def test_semihosting_disabled_adds_nothing(self) -> None:
        config = self.make_config(
            semihosting=SemihostingConfig(enabled=False, target="native")
        )
        self.assertNotIn("-semihosting-config", config.build_command())

    def test_invalid_semihosting_target(self) -> None:
        with self.assertRaises(ValueError):
            SemihostingConfig(enabled=True, target="bogus")

    def test_semihosting_arg_with_comma_rejected(self) -> None:
        with self.assertRaises(ValueError):
            SemihostingConfig(enabled=True, args=("a,b",))

    def test_adc_endpoint(self) -> None:
        config = self.make_config(adc_endpoint="tcp:127.0.0.1:5555")
        command = config.build_command()
        self.assertIn(
            "tasman-adc.stimulus=tcp:127.0.0.1:5555", command
        )

    def test_adc_endpoint_validation(self) -> None:
        self.assertTrue(self.make_config(adc_endpoint="").validate())
        self.assertTrue(self.make_config(adc_endpoint="tcp:1,2").validate())

    def test_deterministic_timing(self) -> None:
        config = self.make_config(deterministic_timing=True)
        command = config.build_command()
        index = command.index("-icount")
        self.assertEqual(command[index + 1], qemu.DEFAULT_ICCOUNT)

    def test_extra_args_appended(self) -> None:
        config = self.make_config(extra_args=("-d", "unimp", "-D", "log.txt"))
        command = config.build_command()
        self.assertEqual(command[-4:], ["-d", "unimp", "-D", "log.txt"])

    def test_missing_executable(self) -> None:
        config = self.make_config(executable="/no/such/qemu")
        errors = config.validate()
        self.assertTrue(any("executable" in error.lower() for error in errors))
        with self.assertRaises(QemuError):
            config.build_command()

    def test_missing_kernel(self) -> None:
        config = self.make_config(kernel=str(self.root / "missing.elf"))
        self.assertTrue(any("not found" in error for error in config.validate()))

    def test_empty_machine(self) -> None:
        config = self.make_config(machine="")
        self.assertTrue(any("machine" in error.lower() for error in config.validate()))

    def test_parse_extra_args(self) -> None:
        self.assertEqual(
            parse_extra_args(" -d unimp -D 'a b.log' "),
            ("-d", "unimp", "-D", "a b.log"),
        )
        self.assertEqual(parse_extra_args("   "), ())

    def test_parse_extra_args_bad_quote(self) -> None:
        with self.assertRaises(QemuError):
            parse_extra_args("'unterminated")


class QemuProcessTests(unittest.TestCase):
    def _wait(self, event: threading.Event, timeout: float = 5.0) -> None:
        if not event.wait(timeout):
            self.fail("timed out waiting for QEMU process callback")

    def test_streams_stdout_and_stderr(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            script = root / "fake_qemu.py"
            script.write_text(
                textwrap.dedent(
                    """
                    import sys, time
                    print("UART hello", end="", flush=True)
                    time.sleep(0.1)
                    print(" world", flush=True)
                    print("qemu warning", file=sys.stderr, flush=True)
                    sys.exit(0)
                    """
                )
            )
            stdout: list[str] = []
            stderr: list[str] = []
            exited = threading.Event()
            codes: list[int] = []

            def on_exit(code: int) -> None:
                codes.append(code)
                exited.set()

            process = QemuProcess(
                [sys.executable, str(script)],
                on_stdout=stdout.append,
                on_stderr=stderr.append,
                on_exited=on_exit,
            )
            pid = process.start()
            self.assertIsInstance(pid, int)
            self._wait(exited)
            self.assertEqual(codes, [0])
            self.assertEqual("".join(stdout), "UART hello world\n")
            self.assertIn("qemu warning", "".join(stderr))
            self.assertFalse(process.is_running)
            self.assertEqual(process.returncode, 0)

    def test_nonzero_exit_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "fail.py"
            script.write_text("import sys; print('oops'); sys.exit(7)\n")
            codes: list[int] = []
            exited = threading.Event()
            process = QemuProcess(
                [sys.executable, str(script)],
                on_exited=lambda code: (codes.append(code), exited.set()),
            )
            process.start()
            self._wait(exited)
            self.assertEqual(codes, [7])
            self.assertEqual(process.returncode, 7)

    def test_stop_running_process(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "sleep.py"
            script.write_text("import time\ntime.sleep(30)\n")
            exited = threading.Event()
            process = QemuProcess(
                [sys.executable, str(script)],
                on_exited=lambda _code: exited.set(),
            )
            process.start()
            time.sleep(0.2)
            self.assertTrue(process.is_running)
            code = process.stop(timeout=3.0)
            self._wait(exited)
            self.assertIsNotNone(code)
            self.assertFalse(process.is_running)

    def test_missing_executable_raises(self) -> None:
        process = QemuProcess(["/no/such/qemu-binary"])
        with self.assertRaises(QemuError):
            process.start()

    def test_double_start_raises(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            script = Path(tmp) / "sleep.py"
            script.write_text("import time\ntime.sleep(30)\n")
            process = QemuProcess([sys.executable, str(script)])
            process.start()
            try:
                with self.assertRaises(QemuError):
                    process.start()
            finally:
                process.stop(timeout=3.0)

    @unittest.skipUnless(
        sys.platform.startswith("linux"),
        "real QEMU UART test is Linux-only in this tree",
    )
    def test_real_qemu_uart_streaming(self) -> None:
        executable = find_default_qemu()
        if not executable:
            self.skipTest("qemu-system-riscv32 not available")
        if not os.access(executable, os.X_OK):
            self.skipTest("qemu-system-riscv32 not executable")
        try:
            machines = subprocess.run(
                [executable, "-M", "help"],
                capture_output=True,
                text=True,
                timeout=10,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            self.skipTest(f"cannot probe QEMU: {exc}")
        if "tasman_emu" not in machines.stdout:
            self.skipTest("QEMU build does not include tasman_emu")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            elf = write_elf(root / "smoke.elf")
            # write_elf's code prints 'A' on UART0 (see README-tasman.md).
            got = threading.Event()
            output: list[str] = []

            def on_stdout(text: str) -> None:
                output.append(text)
                if "A" in "".join(output):
                    got.set()

            process = QemuProcess(
                [
                    executable,
                    "-M",
                    "tasman_emu",
                    "-display",
                    "none",
                    "-monitor",
                    "none",
                    "-serial",
                    "stdio",
                    "-kernel",
                    str(elf),
                ],
                on_stdout=on_stdout,
            )
            process.start()
            try:
                self._wait(got, timeout=10.0)
                self.assertIn("A", "".join(output))
            finally:
                process.stop(timeout=3.0)


if __name__ == "__main__":
    unittest.main()
