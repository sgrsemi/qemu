# Tasman Emulator GUI

A Qt frontend for the Tasman `tasman_emu` machine in this QEMU tree.  It
starts `qemu-system-riscv32`, streams the guest UART to a console view, and
can inject ADC1 stimulus samples through QEMU's external-stimulus protocol.

The GUI is a single-window application with a configuration panel on the left
and UART/QEMU-log tabs on the right.

## Features

* **QEMU target defaults** – the executable is auto-detected from
  `TASMAN_QEMU`, `build-linux/`, `build/`, `build1/`, or `PATH`, and the
  target defaults to `tasman_emu` (`-M tasman_emu`).  The executable, target,
  image and extra arguments can all be changed in the GUI and are remembered
  between runs with `QSettings`.
* **ELF selection** – file dialog, drag-and-drop, recent-file menu, and
  validation of 32-bit little-endian RISC-V ELF images.  Raw images are
  accepted with a warning and are loaded at the flash base by the machine.
* **Semihosting** – one checkbox adds
  `-semihosting-config enable=on,target=native`; the semihosting target
  (`native`/`gdb`/`auto`) and optional arguments are editable.
* **Continuous UART output** – QEMU is run with
  `-display none -monitor none -serial stdio`; stdout is streamed from a
  worker thread into a read-only text view.  Autoscroll, ANSI stripping,
  clearing, and saving the log are available.
* **ADC stimulus** – a built-in TCP stimulus server implements QEMU's
  version 1 `TADC`/`TADR` protocol.  Choose sine, square, sawtooth, triangle
  or DC output, set frequency, amplitude, offset, phase, deterministic noise
  and seed, and preview the waveform.  An external Unix-socket/TCP endpoint
  can be used instead.
* **Process control** – start, stop (SIGTERM, then SIGKILL after 3 s),
  restart, elapsed time, exit status, QEMU stderr, and the last command line.
* **Windows 11 packaging** – a Linux/Fedora cross-build of Windows QEMU plus
  a portable Python/PySide6 7-Zip self-extracting `tasman-gui.exe`.

## Requirements

* Python 3.10 or newer
* PySide6 (preferred) **or** PyQt6, both Qt 6 bindings
* A QEMU riscv32-softmmu build containing the Tasman machine

Install the Python dependency with one of:

```sh
python3 -m pip install PySide6
# or
python3 -m pip install PyQt6
```

On Debian/Ubuntu, the distribution package may be used instead, for example
`sudo apt install python3-pyside6.qtwidgets` or `sudo apt install python3-pyqt6`.
The GUI chooses PySide6 first and falls back to PyQt6.

## Running

From this directory:

```sh
./tasman-gui.py
```

or install it in editable mode:

```sh
python3 -m pip install -e .
tasman-gui
```

or run the module:

```sh
python3 -m tasman_gui
```

The GUI needs a graphical display.  On a remote machine use SSH X11
forwarding (`ssh -X`) or run it on the desktop.  For automated smoke tests
only, use Qt's offscreen platform:

```sh
QT_QPA_PLATFORM=offscreen ./tasman-gui.py
```

### Command line defaults

```sh
./tasman-gui.py --qemu build-linux/qemu-system-riscv32 \
    --kernel /path/to/firmware.elf
```

Other options: `--machine`, `--semihosting`, `--adc-mode
off|internal|external`, `--adc-endpoint`, `--extra-args`, `--icount`.
`--check-qemu` prints the detected QEMU path and exits, which is useful for
diagnostics.  Unknown options are passed to Qt (for example
`-platform offscreen`).

## Packaging into a Linux x86_64 executable

`pack-linux-x64.sh` builds a standalone executable with PyInstaller.  The
build is host-native; the script currently refuses to run on any platform
other than Linux x86_64.

```sh
# GUI only
./pack-linux-x64.sh

# GUI plus the locally built QEMU binary
./pack-linux-x64.sh --bundle-qemu ../build-linux/qemu-system-riscv32
```

By default it creates `.venv-pack/`, installs `requirements-build.txt`
(PyInstaller plus a Qt binding) if needed, and writes
`dist/tasman-gui` as one self-extracting executable.  `--onedir` writes
`dist/tasman-gui/` instead.  Other options: `--no-venv` to use the current
Python environment, `--dry-run` to print the PyInstaller command,
`--recreate-venv` to rebuild the virtualenv, `--wheel-dir DIR` to install
build dependencies from local wheels, and `--no-smoke` to skip the final
`--help` check.  The script accepts `TASMAN_PACK_PYTHON`,
`TASMAN_PACK_VENV`, `TASMAN_PACK_DIST`, and `TASMAN_PACK_WORK` overrides.

Packaging itself does not use the network.  Only installing PySide6,
PyInstaller and their Python dependencies does.  On an offline host, either
prepare the environment once with `--no-venv` / `.venv-pack`, or create a
wheelhouse on a connected machine and use `--wheel-dir`:

```sh
# On a connected Linux x86_64 machine with the same Python version:
python3 -m pip download --only-binary=:all: \
    -r requirements-build.txt -d wheelhouse

# On the offline build host:
./pack-linux-x64.sh --wheel-dir wheelhouse \
    --bundle-qemu ../build-linux/qemu-system-riscv32
```

You still need the Qt/X11/Wayland system libraries on the packaging host.
`--bundle-qemu PATH` adds a Linux x86_64 `qemu-system-riscv32` ELF to the
bundle under `qemu/`.  The GUI prefers that binary after an explicit
`TASMAN_QEMU` override, so a packaged executable runs without a separate
QEMU installation.  QEMU's shared libraries are not bundled; the target
still needs the system libraries that QEMU was linked against.

The executable bundles the GUI, the selected Qt 6 binding and Qt.  Without
`--bundle-qemu` it does **not** include QEMU; put the QEMU build on `PATH`,
select it with **Detect**, or set `TASMAN_QEMU`.  When the executable is
inside e.g. `qemu/dist/`, the GUI also searches `build-linux/` and `build/`
near it.  The bundle is host-native and still needs the target's
X11/Wayland and system libraries; test it on the target distribution.
A one-file build is large (often hundreds of MB) and extracts to a
temporary directory at startup; use `--onedir` when startup time matters.

Creating a fresh virtualenv requires Python's `venv` module.  On
Debian/Ubuntu install `python3-venv` first, or use `--no-venv` with a
preinstalled PyInstaller and Qt binding.

### GitLab pipeline (offline runner)

The GitLab runner does not need internet access.  The single runner image
is defined by
[`tests/docker/ubuntu2604-tasman.docker`](../../tests/docker/ubuntu2604-tasman.docker);
it installs PySide6, PyInstaller, Python's `venv`, `patchelf`, and the Qt
runtime libraries in addition to the QEMU build toolchain.  The packaging
tools live in `/opt/tasman-gui-pack`; `package-gui-job` points
`TASMAN_PACK_PYTHON` at that interpreter so the QEMU build jobs keep using
the system Python.

After changing that file, rebuild and push the image once from a connected
host:

```sh
docker build -t qemu-tasman-build:26.04 \
    -f tests/docker/ubuntu2604-tasman.docker .

docker tag qemu-tasman-build:26.04 \
    <registry>/qemu-tasman-build:26.04

docker push <registry>/qemu-tasman-build:26.04
```

Optional build arguments for an internal PyPI mirror:
`--build-arg PIP_INDEX_URL=... --build-arg PIP_TRUSTED_HOST=...`.  The image
build needs network access; the pipeline job does not.  `package-gui-job`
uses `pull_policy: always` so runners pick up a rebuilt
`qemu-tasman-build:26.04`; use a new tag and update the job if your registry
does not allow moving tags.

`package-gui-job` runs in the `package` stage after the build and test
stages.  It downloads the `build/qemu-system-riscv32` artifact produced by
`build-job`, verifies that the image contains the packaging dependencies,
and runs:

```sh
tools/tasman-gui/pack-linux-x64.sh --no-venv \
    --bundle-qemu build/qemu-system-riscv32
```

It then publishes `artifacts/tasman-gui-linux-x64` plus a SHA-256 file with
the job artifact.  The `gui-test-job` runs the headless GUI tests against
the same built QEMU.  No `pip` or `apt-get` commands run in the pipeline.

## Windows 11 packaging (cross-built on Linux)

Windows containers cannot run on a Linux Docker host, so Windows packaging
uses a separate Fedora Linux builder image.  It contains:

* the MinGW64 cross compiler and Windows glib/pixman/zlib/etc. libraries,
  used to cross-build `qemu-system-riscv32.exe`;
* the official Windows embeddable Python distribution;
* Windows PySide6 and shiboken wheels;
* the 7-Zip `7zSD.sfx` self-extracting module.

PyInstaller is **not** used for Windows: it cannot cross-compile.  Instead,
[make-windows-portable.sh](make-windows-portable.sh) assembles a portable
payload (`python/`, `app/`, `qemu/`) and wraps it in a 7-Zip self-extracting
executable.  The resulting `tasman-gui.exe` extracts itself and starts
`python\pythonw.exe app\tasman-gui.py`.  This is a single Windows exe without
requiring Wine or a Windows build runner.

### Build the Windows builder image

On a host with internet access:

```sh
docker build -t qemu-tasman-win-builder:42 \
    -f tests/docker/fedora42-win-builder.docker .
```

The image build downloads the Windows Python embeddable archive, Windows
PySide6 wheels, and the 7-Zip SFX module.  Push the image to the registry
used by the Docker runner.  No Windows runner is required.

### Build QEMU and package the GUI

```sh
# Download/extract subprojects.tar.xz into the source tree first.
./tools/tasman-gui/build-windows-cross.sh build-windows

./tools/tasman-gui/make-windows-portable.sh \
    --qemu-bundle build-windows/qemu-bundle \
    --output artifacts/tasman-gui-windows-x64.exe
```

`build-windows-cross.sh` produces `build-windows/qemu-bundle/` with
`qemu-system-riscv32.exe` and the Windows runtime DLLs.  The portable packager
adds the GUI sources, Python, Qt/PySide6, and QEMU, then creates the final exe.

### Windows GitLab jobs

`build-windows-job` and `package-windows-job` run on the Linux Docker image
above (`qemu-tasman-win-builder:42`), not on a Windows runner.  They publish:

* `build-windows/qemu-bundle/`
* `artifacts/tasman-gui-windows-x64.exe`
* `artifacts/tasman-gui-windows-x64.exe.sha256`

The final exe is unsigned and uses 7-Zip self-extraction to a temporary
directory at startup.  Test it on Windows 11 before distribution.

## Typical session

1. Start the GUI.  It detects `build-linux/qemu-system-riscv32`.
2. Choose an ELF such as `sdk/application/systests/helloworld/helloworld.elf`
   (or drag it onto the window).
3. Optionally enable semihosting.
4. Press **Start emulation** (F5).  UART output appears in the first tab.
5. To feed the ADC, choose **Built-in waveform generator**, set the waveform,
   and start.  The GUI binds a loopback TCP port before launching QEMU and
   passes `-global tasman-adc.stimulus=tcp:127.0.0.1:<port>`.
6. Press **Stop emulation** (Shift+F5) when finished.

### ADC stimulus defaults

| Setting | Default | Notes |
| --- | --- | --- |
| Mode | Disabled | Select *Built-in waveform generator* to inject samples |
| Waveform | sine | sine, square, sawtooth, triangle, dc |
| Frequency | 10 kHz | ignored for DC |
| Amplitude | 600 mV peak | QEMU's default ADC reference is 1.2 V |
| Offset | 600 mV | useful to keep the signal inside 0..1.2 V |
| Phase | 0 cycles | 0.25 is a quarter period |
| Noise | 0 mV | deterministic, keyed by timestamp and seed |

The ADC test in the SDK samples at 200 kHz and expects a 50 kHz signal.  Set
frequency to 50 kHz for that test, and enable **Deterministic virtual time**
(`-icount shift=5,align=off,sleep=off`) to make the timestamps reproducible.
The GUI does not change QEMU's ADC clock/reference defaults; use extra
arguments such as
`-global tasman-adc.clock-hz=20000000 -global tasman-adc.vref-uv=600000` if
needed.

The external mode does not start a server in the GUI.  Point it at an
existing stimulus process, for example:

```sh
python3 scripts/tasman-adc-stimulus.py tcp:127.0.0.1:5555 \
    --waveform sine --freq 50000 --offset-uv 600000 --amplitude-uv 600000
```

Then select **External stimulus endpoint** and enter
`tcp:127.0.0.1:5555`.

## Layout

```
+---------------------------------------------------------------+
| toolbar: Start | Stop | Restart | Open | Save | Clear          |
+---------------------+-----------------------------------------+
| Emulator target     | UART output | QEMU log                  |
| Semihosting         |                                           |
| ADC stimulus        |  guest UART, continuously appended        |
| Advanced            |                                           |
+---------------------+-----------------------------------------+
| status: QEMU state | ADC state | elapsed                       |
+---------------------------------------------------------------+
```

## Design

| Module | Responsibility |
| --- | --- |
| `tasman_gui/qemu.py` | executable detection, ELF inspection, command construction, `QemuProcess` |
| `tasman_gui/stimulus.py` | `TADC`/`TADR` codec, waveform generator, TCP/Unix stimulus server |
| `tasman_gui/main_window.py` | Qt widgets, settings, process/stimulus lifecycle |
| `tasman_gui/waveform_preview.py` | `QPainter` waveform preview |
| `tasman_gui/qtcompat.py` | PySide6/PyQt6 import shim |
| `tasman_gui/app.py` | application bootstrap and CLI options |
| `pack-linux-x64.sh` | Linux x86_64 PyInstaller packaging |
| `build-windows-cross.sh` | Linux/MinGW cross-build of Windows QEMU and DLL bundle |
| `make-windows-portable.sh` | portable Windows Python/PySide6 7-Zip SFX packager |

The protocol is request/reply: QEMU sends `TADC` plus a batch of virtual
timestamps and the GUI replies with one signed 32-bit microvolt value per
timestamp.  All integers are little-endian.  See [`docs/system/riscv/tasman.rst`](../../docs/system/riscv/tasman.rst)
for the device-side description.

## Tests

The core modules do not import Qt, so they can be tested headlessly:

```sh
cd tools/tasman-gui
python3 -m unittest discover -s tests -t . -v
```

The GUI smoke test is skipped automatically when neither PySide6 nor PyQt6 is
installed.  On Linux, two optional end-to-end tests use the in-tree
`qemu-system-riscv32` when it contains `tasman_emu`: one boots a tiny ELF and
checks UART streaming, and one boots an ADC probe and checks that the internal
stimulus server produces the expected `0800` sample (600 mV with the default
1.2 V reference).  They are skipped when QEMU or the Tasman machine is not
available.

To run the Qt smoke test on a headless host with a real Qt installation:

```sh
QT_QPA_PLATFORM=offscreen python3 -m unittest discover -s tests -t . -v
```

## Troubleshooting

* **`QEMU executable not found`** – run **Detect**, set `TASMAN_QEMU`, or
  browse to `build-linux/qemu-system-riscv32`.  On macOS the Linux binary in
  `build-linux/` is not runnable; use the native `build/` binary.
* **No UART output** – check the QEMU log tab for a loading or startup error.
  The GUI always supplies `-serial stdio`; a guest that never writes UART0
  produces no output.
* **`Could not load ... ADI`/ADC errors** – the internal stimulus server must
  be reachable on loopback.  Check that no firewall blocks the chosen port;
  the GUI uses an ephemeral port by default.  The status bar shows batches,
  samples and the latest value.
* **Qt platform plugin error** – install the Qt platform plugin for your
  display server (X11/Wayland) or use `QT_QPA_PLATFORM=offscreen` for tests.
* **PySide6 import error** – install one of the bindings shown above.  Only
  Qt 6 bindings are supported.
