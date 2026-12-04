# SPDX-License-Identifier: GPL-2.0-or-later
"""QEMU discovery, command construction and process handling for the Tasman GUI.

This module deliberately has no Qt dependency so that the command line and
process plumbing can be tested on machines without a GUI toolkit.
"""

from __future__ import annotations

import codecs
import logging
import os
import select
import shlex
import shutil
import signal
import struct
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Mapping, Sequence

LOG = logging.getLogger(__name__)

QEMU_BASENAME = "qemu-system-riscv32"
DEFAULT_MACHINE = "tasman_emu"
DEFAULT_ICCOUNT = "shift=5,align=off,sleep=off"

ELF_MAGIC = b"\x7fELF"
ELF_MACHINE_RISCV = 243
ELF_CLASS_32 = 1
ELF_DATA_LSB = 1
ELF_TYPE_EXEC = 2
ELF_TYPE_DYN = 3

#: Build directories searched below the QEMU source tree, in priority order.
#: The host-native build (``build/`` on macOS, ``build-linux/`` on Linux) is
#: preferred, but binary-format checks below also skip an incompatible build.
BUILD_DIR_CANDIDATES = (
    "build-linux",
    "build",
    "build1",
    "build-riscv32",
    "build-windows",
    os.path.join("build-windows", "qemu-bundle"),
    os.path.join("build", "tasman"),
)

_MACHO_MAGICS = (
    b"\xfe\xed\xfa\xce",
    b"\xce\xfa\xed\xfe",
    b"\xfe\xed\xfa\xcf",
    b"\xcf\xfa\xed\xfe",
    b"\xca\xfe\xba\xbe",
)

SEMIHOSTING_TARGETS = ("native", "gdb", "auto")


class QemuError(RuntimeError):
    """Raised when QEMU cannot be configured, launched or inspected."""


class ElfError(QemuError):
    """Raised when an image is an ELF file that the RISC-V target rejects."""


@dataclass(frozen=True)
class ElfInfo:
    """Information extracted from a 32-bit little-endian RISC-V ELF."""

    path: Path
    elf_class: int
    data_encoding: int
    e_type: int
    machine: int
    entry: int

    def describe(self) -> str:
        kind = {ELF_TYPE_EXEC: "executable", ELF_TYPE_DYN: "PIE/shared"}.get(
            self.e_type, f"type {self.e_type}"
        )
        return (
            f"RV32 little-endian {kind} ELF, entry 0x{self.entry:08x}"
        )


@dataclass(frozen=True)
class SemihostingConfig:
    """The ``-semihosting-config`` options."""

    enabled: bool = False
    target: str = "native"
    args: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if self.target not in SEMIHOSTING_TARGETS:
            raise ValueError(
                f"semihosting target must be one of {', '.join(SEMIHOSTING_TARGETS)}"
            )
        for arg in self.args:
            if "," in arg:
                raise ValueError(
                    "semihosting arguments cannot contain commas; QEMU uses "
                    "commas to separate -semihosting-config options"
                )

    def option_string(self) -> str:
        parts = ["enable=on" if self.enabled else "enable=off"]
        if self.enabled:
            parts.append(f"target={self.target}")
            parts.extend(f"arg={arg}" for arg in self.args if arg)
        return ",".join(parts)

    def qemu_args(self) -> list[str]:
        if not self.enabled:
            return []
        return ["-semihosting-config", self.option_string()]


@dataclass
class QemuConfig:
    """Everything needed to launch qemu-system-riscv32 for Tasman."""

    executable: str = ""
    machine: str = DEFAULT_MACHINE
    kernel: str = ""
    semihosting: SemihostingConfig = field(default_factory=SemihostingConfig)
    adc_endpoint: str | None = None
    extra_args: tuple[str, ...] = ()
    serial: str = "stdio"
    monitor: str = "none"
    display: str = "none"
    deterministic_timing: bool = False

    def validate(self) -> list[str]:
        """Return a list of human-readable configuration errors."""

        errors: list[str] = []
        if not self.executable.strip():
            errors.append("No QEMU executable selected.")
        elif resolve_qemu_executable(self.executable) is None:
            errors.append(
                f"QEMU executable not found or not executable: {self.executable}"
            )
        if not self.machine.strip():
            errors.append("No machine/target selected.")
        if self.kernel:
            if not Path(self.kernel).is_file():
                errors.append(f"Kernel/ELF image not found: {self.kernel}")
        if self.adc_endpoint is not None:
            endpoint = self.adc_endpoint.strip()
            if not endpoint:
                errors.append("ADC stimulus endpoint is empty.")
            elif "," in endpoint:
                errors.append("ADC stimulus endpoint cannot contain a comma.")
            elif any(ch.isspace() for ch in endpoint):
                errors.append("ADC stimulus endpoint cannot contain whitespace.")
        if self.semihosting.enabled:
            if self.semihosting.target not in SEMIHOSTING_TARGETS:
                errors.append(
                    "Semihosting target must be native, gdb or auto."
                )
        return errors

    def build_command(self) -> list[str]:
        """Build the QEMU argv list, raising :class:`QemuError` on bad input."""

        errors = self.validate()
        if errors:
            raise QemuError("\n".join(errors))

        command = [
            self.executable,
            "-M",
            self.machine,
            "-display",
            self.display,
            "-monitor",
            self.monitor,
            "-serial",
            self.serial,
        ]
        if self.deterministic_timing:
            command += ["-icount", DEFAULT_ICCOUNT]
        if self.kernel:
            command += ["-kernel", self.kernel]
        command += self.semihosting.qemu_args()
        if self.adc_endpoint:
            command += [
                "-global",
                f"tasman-adc.stimulus={self.adc_endpoint}",
            ]
        command += list(self.extra_args)
        return command

    def command_string(self) -> str:
        return shlex.join(self.build_command())


def _repo_root() -> Path:
    # <qemu>/tools/tasman-gui/tasman_gui/qemu.py
    path = Path(__file__).resolve()
    try:
        return path.parents[3]
    except IndexError:
        # Frozen applications may live at a shallow path.
        return path.parent


def resolve_qemu_executable(value: str) -> str | None:
    """Resolve an absolute/relative path or a name looked up on ``PATH``."""

    if not value:
        return None
    text = os.path.expandvars(os.path.expanduser(value.strip()))
    if not text:
        return None

    path = Path(text)
    looks_like_path = (
        path.is_absolute()
        or path.parent != Path(".")
        or os.sep in text
        or (os.altsep is not None and os.altsep in text)
    )
    if looks_like_path:
        if path.is_file() and (os.name == "nt" or os.access(path, os.X_OK)):
            return str(path.resolve())
        return None

    found = shutil.which(text)
    if not found:
        return None
    candidate = Path(found)
    if candidate.is_file() and (os.name == "nt" or os.access(candidate, os.X_OK)):
        return str(candidate.resolve())
    return None


def _binary_format(path: Path) -> str | None:
    """Return 'elf', 'macho', 'pe' or None for an unknown/script file."""

    try:
        with path.open("rb") as stream:
            magic = stream.read(4)
    except OSError:
        return None
    if magic == ELF_MAGIC:
        return "elf"
    if magic in _MACHO_MAGICS:
        return "macho"
    if magic.startswith(b"MZ"):
        return "pe"
    return None


def _host_binary_compatible(path: Path) -> bool:
    """Reject an executable built for a different host format."""

    fmt = _binary_format(path)
    if fmt is None:
        # Shell wrappers and scripts are acceptable.
        return True
    if sys.platform == "darwin":
        return fmt == "macho"
    if os.name == "nt":
        return fmt == "pe"
    return fmt == "elf"


def _build_dir_candidates() -> tuple[str, ...]:
    if sys.platform == "darwin":
        return ("build", "build-linux", "build1", "build-riscv32",
                os.path.join("build", "tasman"))
    return BUILD_DIR_CANDIDATES


def _bundle_roots() -> list[Path]:
    """Directories that may contain a QEMU binary bundled with the GUI.

    PyInstaller uses ``sys._MEIPASS`` and, for onedir builds, an
    ``_internal`` directory.  The portable Windows layout stores QEMU as a
    sibling of the embedded ``python`` directory, so the parent of the Python
    executable is searched as well.
    """

    roots: list[Path] = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        roots.append(Path(meipass))
    executable_dir = Path(sys.executable).resolve().parent
    if getattr(sys, "frozen", False):
        candidates = (executable_dir, executable_dir / "_internal")
    else:
        # Portable layout: <root>/python/pythonw.exe with <root>/qemu/.
        candidates = (executable_dir.parent,)
    for candidate in candidates:
        resolved = candidate.resolve()
        if resolved not in roots:
            roots.append(resolved)
    return roots


def _ensure_executable(path: Path) -> bool:
    if os.name == "nt":
        return True
    if os.access(path, os.X_OK):
        return True
    try:
        path.chmod(path.stat().st_mode | 0o111)
    except OSError:
        return False
    return os.access(path, os.X_OK)


def find_bundled_qemu() -> str | None:
    """Return the QEMU binary shipped inside a frozen or portable payload."""

    names = [QEMU_BASENAME, QEMU_BASENAME + ".exe"]
    for root in _bundle_roots():
        for name in names:
            for relative in (Path("qemu") / name, Path(name)):
                candidate = root / relative
                if (
                    candidate.is_file()
                    and _ensure_executable(candidate)
                    and _host_binary_compatible(candidate)
                ):
                    return str(candidate.resolve())
    return None


def find_default_qemu(
    repo_root: str | os.PathLike[str] | None = None,
    env: Mapping[str, str] | None = None,
) -> str | None:
    """Find the most suitable qemu-system-riscv32 for this checkout.

    ``TASMAN_QEMU`` takes precedence, then a QEMU binary bundled by the
    installer, then the usual in-tree build directories near this checkout
    and near a packaged executable, then the host ``PATH``.  Executables
    whose object format does not match the host are skipped when possible;
    ``TASMAN_QEMU`` is always honoured exactly as given.
    """

    env = os.environ if env is None else env
    override = env.get("TASMAN_QEMU", "").strip()
    if override:
        resolved = resolve_qemu_executable(override)
        if resolved:
            return resolved

    bundled = find_bundled_qemu()
    if bundled:
        return bundled

    root = Path(repo_root) if repo_root is not None else _repo_root()
    if repo_root is not None:
        roots = [root]
    else:
        roots = []
        executable_dir = Path(sys.executable).resolve().parent
        ancestor = executable_dir
        for _ in range(6):
            resolved = ancestor.resolve()
            if resolved not in roots:
                roots.append(resolved)
            if ancestor.parent == ancestor:
                break
            ancestor = ancestor.parent
        for candidate_root in (root, Path.cwd()):
            resolved = candidate_root.resolve()
            if resolved not in roots:
                roots.append(resolved)
    names = [QEMU_BASENAME, QEMU_BASENAME + ".exe"]
    for search_root in roots:
        for subdir in _build_dir_candidates():
            for name in names:
                candidate = search_root / subdir / name
                if (
                    candidate.is_file()
                    and (os.name == "nt" or os.access(candidate, os.X_OK))
                    and _host_binary_compatible(candidate)
                ):
                    return str(candidate.resolve())

    for name in names:
        found = shutil.which(name)
        if found and _host_binary_compatible(Path(found)):
            return str(Path(found).resolve())
    return None


def inspect_image(path: str | os.PathLike[str]) -> ElfInfo | None:
    """Inspect an image file.

    Returns :class:`ElfInfo` for a supported RISC-V ELF, ``None`` for a
    non-ELF raw image, and raises :class:`ElfError` for an ELF that the
    RV32 target cannot execute.
    """

    image = Path(path)
    if not image.is_file():
        raise ElfError(f"Image not found: {image}")
    try:
        with image.open("rb") as stream:
            header = stream.read(64)
    except OSError as exc:
        raise ElfError(f"Cannot read {image}: {exc}") from exc

    if not header.startswith(ELF_MAGIC):
        return None
    if len(header) < 52:
        raise ElfError(f"{image} is truncated and is not a valid ELF file.")

    ident = header[:16]
    elf_class = ident[4]
    data_encoding = ident[5]
    if elf_class != ELF_CLASS_32:
        raise ElfError(
            f"{image} is a {64 if elf_class == 2 else 'unknown'}-bit ELF; "
            "qemu-system-riscv32 requires a 32-bit ELF."
        )
    if data_encoding != ELF_DATA_LSB:
        raise ElfError(f"{image} is not a little-endian ELF.")

    fields = struct.unpack_from("<16sHHIIIIIHHHHHH", header, 0)
    e_type = fields[1]
    e_machine = fields[2]
    e_entry = fields[4]

    if e_machine != ELF_MACHINE_RISCV:
        raise ElfError(
            f"{image} targets ELF machine {e_machine}, not RISC-V (243)."
        )
    if e_type not in (ELF_TYPE_EXEC, ELF_TYPE_DYN):
        raise ElfError(
            f"{image} is not an executable ELF (e_type={e_type}); "
            "select an ET_EXEC or ET_DYN image."
        )
    return ElfInfo(
        path=image,
        elf_class=elf_class,
        data_encoding=data_encoding,
        e_type=e_type,
        machine=e_machine,
        entry=e_entry,
    )


def parse_extra_args(text: str) -> tuple[str, ...]:
    """Split the GUI's extra-arguments field using shell quoting rules."""

    if not text or not text.strip():
        return ()
    try:
        return tuple(shlex.split(text, posix=True))
    except ValueError as exc:
        raise QemuError(f"Cannot parse extra QEMU arguments: {exc}") from exc


def format_command(command: Sequence[str]) -> str:
    return shlex.join(list(command))


class QemuProcess:
    """Run QEMU and stream stdout/stderr to callbacks from worker threads.

    Callbacks are invoked from background threads.  Qt callers should emit a
    signal from the callback rather than touching widgets directly.
    """

    def __init__(
        self,
        command: Sequence[str],
        *,
        on_stdout: Callable[[str], None] | None = None,
        on_stderr: Callable[[str], None] | None = None,
        on_exited: Callable[[int], None] | None = None,
        cwd: str | os.PathLike[str] | None = None,
        env: Mapping[str, str] | None = None,
    ) -> None:
        self.command = list(command)
        self._on_stdout = on_stdout
        self._on_stderr = on_stderr
        self._on_exited = on_exited
        self._cwd = os.fspath(cwd) if cwd is not None else None
        self._env = dict(env) if env is not None else None
        self._process: subprocess.Popen[bytes] | None = None
        self._pump_threads: list[threading.Thread] = []
        self._watch_thread: threading.Thread | None = None
        self._exit_lock = threading.Lock()
        self._exit_reported = False
        self._started_at: float | None = None
        self._returncode: int | None = None

    # -- state ---------------------------------------------------------
    @property
    def pid(self) -> int | None:
        return self._process.pid if self._process is not None else None

    @property
    def is_running(self) -> bool:
        return self._process is not None and self._process.poll() is None

    @property
    def returncode(self) -> int | None:
        if self._process is not None and self._process.poll() is not None:
            return self._process.returncode
        return self._returncode

    @property
    def elapsed(self) -> float:
        return 0.0 if self._started_at is None else time.monotonic() - self._started_at

    # -- lifecycle -----------------------------------------------------
    def start(self) -> int:
        if self._process is not None:
            raise QemuError("QEMU process has already been started.")
        popen_kwargs: dict[str, object] = {}
        if os.name == "posix":
            popen_kwargs["start_new_session"] = True
        else:  # pragma: no cover - exercised on Windows
            popen_kwargs["creationflags"] = getattr(
                subprocess, "CREATE_NEW_PROCESS_GROUP", 0
            )
        try:
            self._process = subprocess.Popen(
                self.command,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                cwd=self._cwd,
                env=self._env,
                bufsize=0,
                **popen_kwargs,
            )
        except OSError as exc:
            self._process = None
            raise QemuError(f"Cannot start QEMU: {exc}") from exc

        self._started_at = time.monotonic()
        stdout = self._process.stdout
        stderr = self._process.stderr
        assert stdout is not None and stderr is not None

        stdout_thread = threading.Thread(
            target=self._pump,
            args=(stdout, self._on_stdout, "qemu-stdout"),
            name="qemu-stdout",
            daemon=True,
        )
        stderr_thread = threading.Thread(
            target=self._pump,
            args=(stderr, self._on_stderr, "qemu-stderr"),
            name="qemu-stderr",
            daemon=True,
        )
        self._pump_threads = [stdout_thread, stderr_thread]
        for thread in self._pump_threads:
            thread.start()

        self._watch_thread = threading.Thread(
            target=self._watch, name="qemu-wait", daemon=True
        )
        self._watch_thread.start()
        return self._process.pid

    def request_stop(self) -> None:
        """Ask QEMU to terminate (SIGTERM on POSIX)."""

        process = self._process
        if process is None or process.poll() is not None:
            return
        try:
            if os.name == "posix":
                os.killpg(os.getpgid(process.pid), signal.SIGTERM)
            else:  # pragma: no cover - exercised on Windows
                process.terminate()
        except (ProcessLookupError, PermissionError, OSError):
            LOG.debug("could not send terminate signal to QEMU", exc_info=True)

    def kill(self) -> None:
        """Forcefully terminate QEMU."""

        process = self._process
        if process is None or process.poll() is not None:
            return
        try:
            if os.name == "posix":
                os.killpg(os.getpgid(process.pid), signal.SIGKILL)
            else:  # pragma: no cover - exercised on Windows
                process.kill()
        except (ProcessLookupError, PermissionError, OSError):
            LOG.debug("could not kill QEMU", exc_info=True)

    def wait(self, timeout: float | None = None) -> int:
        if self._process is None:
            raise QemuError("QEMU has not been started.")
        return self._process.wait(timeout=timeout)

    def stop(self, timeout: float = 3.0) -> int | None:
        """Terminate and reap QEMU, escalating to SIGKILL on timeout."""

        if self._process is None:
            return None
        if self._process.poll() is None:
            self.request_stop()
            try:
                self._process.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                LOG.warning("QEMU did not exit in %.1f s; killing it", timeout)
                self.kill()
                try:
                    self._process.wait(timeout=timeout)
                except subprocess.TimeoutExpired:
                    LOG.error("QEMU did not exit after SIGKILL")
        return self._process.returncode

    # -- internals -----------------------------------------------------
    def _watch(self) -> None:
        assert self._process is not None
        try:
            code = self._process.wait()
        except Exception:  # pragma: no cover - defensive
            LOG.exception("error while waiting for QEMU")
            code = -1
        self._returncode = code
        # Let the pump threads drain the final bytes before notifying the UI.
        for thread in self._pump_threads:
            thread.join(timeout=2.0)
        with self._exit_lock:
            if self._exit_reported:
                return
            self._exit_reported = True
        callback = self._on_exited
        if callback is not None:
            try:
                callback(code)
            except Exception:  # pragma: no cover - callback is app code
                LOG.exception("on_exited callback failed")

    def _pump(
        self,
        stream,
        callback: Callable[[str], None] | None,
        thread_name: str,
    ) -> None:
        decoder = codecs.getincrementaldecoder("utf-8")("replace")
        pending: list[str] = []
        pending_len = 0
        last_emit = time.monotonic()
        use_select = os.name != "nt"
        fd = stream.fileno()

        def flush() -> None:
            nonlocal pending, pending_len, last_emit
            if not pending:
                return
            text = "".join(pending)
            pending = []
            pending_len = 0
            last_emit = time.monotonic()
            if callback is not None:
                try:
                    callback(text)
                except Exception:  # pragma: no cover - callback is app code
                    LOG.exception("%s callback failed", thread_name)

        try:
            while True:
                if use_select:
                    try:
                        ready, _, _ = select.select([fd], [], [], 0.05)
                    except (OSError, ValueError):
                        use_select = False
                        ready = [fd]
                    if not ready:
                        flush()
                        continue
                try:
                    chunk = os.read(fd, 8192)
                except OSError:
                    break
                if not chunk:
                    break
                text = decoder.decode(chunk)
                if text:
                    pending.append(text)
                    pending_len += len(text)
                now = time.monotonic()
                if (not use_select) or pending_len >= 4096 or (now - last_emit) >= 0.05:
                    flush()
            tail = decoder.decode(b"", final=True)
            if tail:
                pending.append(tail)
                pending_len += len(tail)
            flush()
        finally:
            try:
                stream.close()
            except OSError:
                pass
