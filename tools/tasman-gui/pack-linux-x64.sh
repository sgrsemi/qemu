#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-2.0-or-later
# Build a standalone Linux x86_64 executable for the Tasman GUI.
set -euo pipefail

ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd -P)"
cd "$ROOT"

APP_NAME="tasman-gui"
ENTRY="$ROOT/tasman-gui.py"
PYTHON="${TASMAN_PACK_PYTHON:-python3}"
VENV_DIR="${TASMAN_PACK_VENV:-$ROOT/.venv-pack}"
DIST_DIR="${TASMAN_PACK_DIST:-$ROOT/dist}"
WORK_DIR="${TASMAN_PACK_WORK:-$ROOT/build}"

USE_VENV=1
ONEDIR=0
SMOKE=1
RECREATE_VENV=0
DRY_RUN=0
BUNDLE_QEMU=""
WHEEL_DIR=""

usage() {
    cat <<EOF
Usage: $(basename "$0") [options]

Build the Tasman GUI into a standalone executable with PyInstaller.
Only Linux x86_64 is supported; the build is host-native.

Options:
  --no-venv           Use the current Python instead of .venv-pack
  --venv PATH         Use/create a virtualenv at PATH
  --recreate-venv     Delete and recreate the virtualenv first
  --onefile           Produce one self-extracting executable (default)
  --onedir            Produce a directory with the executable and libraries
  --bundle-qemu PATH  Include a Linux x86_64 qemu-system-riscv32 in the bundle
  --wheel-dir DIR     Install build dependencies from local wheels only (offline)
  --no-smoke          Skip the final \`--help\` smoke test
  --dry-run           Print the build command without installing or building
  -h, --help          Show this help

Environment:
  TASMAN_PACK_PYTHON  Python interpreter for creating the venv (default: python3)
  TASMAN_PACK_VENV    Virtualenv directory (default: $ROOT/.venv-pack)
  TASMAN_PACK_DIST    Output directory (default: $ROOT/dist)
  TASMAN_PACK_WORK    PyInstaller work directory (default: $ROOT/build)

The resulting executable bundles PySide6/Qt and the GUI code.  With
--bundle-qemu it also includes the given qemu-system-riscv32 binary.  It does
not bundle QEMU's shared libraries; select it in the GUI, put it on PATH, or
set TASMAN_QEMU for non-bundled runs.  Use --wheel-dir to create the
virtualenv from a local wheelhouse without network access.
EOF
}

die() {
    printf 'error: %s\n' "$*" >&2
    exit 1
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --no-venv)
            USE_VENV=0
            ;;
        --venv)
            [[ $# -ge 2 ]] || die "--venv requires a path"
            VENV_DIR="$2"
            USE_VENV=1
            shift
            ;;
        --recreate-venv)
            RECREATE_VENV=1
            ;;
        --onefile)
            ONEDIR=0
            ;;
        --onedir)
            ONEDIR=1
            ;;
        --bundle-qemu)
            [[ $# -ge 2 ]] || die "--bundle-qemu requires a path"
            BUNDLE_QEMU="$2"
            shift
            ;;
        --wheel-dir)
            [[ $# -ge 2 ]] || die "--wheel-dir requires a path"
            WHEEL_DIR="$2"
            shift
            ;;
        --no-smoke)
            SMOKE=0
            ;;
        --dry-run)
            DRY_RUN=1
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            die "unknown option: $1 (try --help)"
            ;;
    esac
    shift
done

uname_s="$(uname -s)"
uname_m="$(uname -m)"
if [[ "$uname_s" != "Linux" ]]; then
    die "packaging currently supports Linux x86_64 only (detected $uname_s/$uname_m)"
fi
case "$uname_m" in
    x86_64|amd64) ;;
    *)
        die "packaging currently supports Linux x86_64 only (detected $uname_s/$uname_m)"
        ;;
esac

command -v realpath >/dev/null 2>&1 || die "realpath not found"
if [[ "$USE_VENV" == 1 ]]; then
    VENV_DIR="$(realpath -m -- "$VENV_DIR")"
    case "$VENV_DIR" in
        "/"|""|"/tmp"|"/var"|"/usr"|"/home"|"/root"|"${HOME:-}"|"$ROOT")
            die "refusing to use unsafe venv path: $VENV_DIR"
            ;;
    esac
fi
DIST_DIR="$(realpath -m -- "$DIST_DIR")"
WORK_DIR="$(realpath -m -- "$WORK_DIR")"
[[ -n "$DIST_DIR" && "$DIST_DIR" != "/" ]] || \
    die "unsafe output directory: $DIST_DIR"

command -v "$PYTHON" >/dev/null 2>&1 || \
    die "Python interpreter not found: $PYTHON"
"$PYTHON" -c 'import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)' || \
    die "$PYTHON must be Python 3.10 or newer"
"$PYTHON" -c 'import struct; raise SystemExit(0 if struct.calcsize("P") == 8 else 1)' || \
    die "$PYTHON must be a 64-bit interpreter to build this Linux x86_64 executable"
[[ -f "$ENTRY" ]] || die "entry point not found: $ENTRY"

if [[ -n "$BUNDLE_QEMU" ]]; then
    BUNDLE_QEMU="$(realpath -m -- "$BUNDLE_QEMU")"
    [[ -f "$BUNDLE_QEMU" ]] || \
        die "--bundle-qemu file not found: $BUNDLE_QEMU"
    [[ -x "$BUNDLE_QEMU" ]] || \
        die "--bundle-qemu file is not executable: $BUNDLE_QEMU"
    [[ "$(basename -- "$BUNDLE_QEMU")" == "qemu-system-riscv32" ]] || \
        die "--bundle-qemu must be a file named qemu-system-riscv32"
    if ! "$PYTHON" - "$BUNDLE_QEMU" <<'PY'
import struct
import sys

with open(sys.argv[1], "rb") as stream:
    data = stream.read(20)
ok = (
    len(data) == 20
    and data[:4] == b"\x7fELF"
    and data[4] == 2  # ELFCLASS64
    and data[5] == 1  # little-endian
    and struct.unpack_from("<H", data, 18)[0] == 62  # EM_X86_64
)
raise SystemExit(0 if ok else 1)
PY
    then
        die "--bundle-qemu must be a Linux x86_64 ELF executable: $BUNDLE_QEMU"
    fi
fi

if [[ -n "$WHEEL_DIR" ]]; then
    WHEEL_DIR="$(realpath -m -- "$WHEEL_DIR")"
    [[ -d "$WHEEL_DIR" ]] || \
        die "--wheel-dir directory not found: $WHEEL_DIR"
fi

if [[ "$USE_VENV" == 1 ]]; then
    VENV_PY="$VENV_DIR/bin/python"
    BUILD_PY="$VENV_PY"
    if [[ "$DRY_RUN" == 1 ]]; then
        echo "would use virtualenv: $VENV_DIR"
    else
        if [[ "$RECREATE_VENV" == 1 ]]; then
            rm -rf -- "$VENV_DIR"
        fi
        if [[ -e "$VENV_DIR" || -L "$VENV_DIR" ]]; then
            if [[ ! -x "$VENV_PY" ]]; then
                die "$VENV_DIR exists but is not a virtualenv; remove it or use --recreate-venv"
            fi
        else
            echo "Creating virtualenv in $VENV_DIR"
            if ! "$PYTHON" -m venv "$VENV_DIR"; then
                rm -rf -- "$VENV_DIR"
                die "could not create a virtualenv; install python3-venv (Debian/Ubuntu) or use --no-venv"
            fi
        fi
        if ! "$BUILD_PY" -m pip --version >/dev/null 2>&1; then
            die "virtualenv at $VENV_DIR has no working pip; recreate it or use --no-venv"
        fi
        if ! "$BUILD_PY" -c \
            'import importlib.util as u; raise SystemExit(0 if (u.find_spec("PyInstaller") and (u.find_spec("PySide6") or u.find_spec("PyQt6"))) else 1)' \
            >/dev/null 2>&1; then
            if [[ -n "$WHEEL_DIR" ]]; then
                echo "Installing build dependencies from $WHEEL_DIR"
                "$BUILD_PY" -m pip install --no-index \
                    --find-links "$WHEEL_DIR" \
                    -r "$ROOT/requirements-build.txt"
            else
                echo "Installing build dependencies (PyInstaller + Qt bindings)"
                "$BUILD_PY" -m pip install -r "$ROOT/requirements-build.txt"
            fi
        fi
    fi
else
    BUILD_PY="$PYTHON"
    if [[ "$DRY_RUN" != 1 ]]; then
        if ! "$BUILD_PY" -c \
            'import importlib.util as u; raise SystemExit(0 if (u.find_spec("PyInstaller") and (u.find_spec("PySide6") or u.find_spec("PyQt6"))) else 1)' \
            >/dev/null 2>&1; then
            die "PyInstaller and PySide6/PyQt6 are required; install -r requirements-build.txt or omit --no-venv"
        fi
    fi
fi

BINDING_ARGS=()
if [[ "$DRY_RUN" == 1 ]]; then
    BINDING_ARGS=(--exclude-module PyQt6 --exclude-module PyQt5)
elif "$BUILD_PY" -c \
    'import importlib.util as u; raise SystemExit(0 if u.find_spec("PySide6") else 1)' \
    >/dev/null 2>&1; then
    BINDING_ARGS=(--exclude-module PyQt6 --exclude-module PyQt5)
elif "$BUILD_PY" -c \
    'import importlib.util as u; raise SystemExit(0 if u.find_spec("PyQt6") else 1)' \
    >/dev/null 2>&1; then
    BINDING_ARGS=(--exclude-module PySide6 --exclude-module PyQt5)
else
    die "no Qt 6 binding found in $BUILD_PY"
fi

PYI_ARGS=(
    --noconfirm
    --clean
    --log-level INFO
    --name "$APP_NAME"
    --paths "$ROOT"
    --collect-submodules tasman_gui
    --distpath "$DIST_DIR"
    --workpath "$WORK_DIR"
    --specpath "$WORK_DIR"
)
if [[ "$ONEDIR" == 1 ]]; then
    PYI_ARGS+=(--onedir)
else
    PYI_ARGS+=(--onefile)
fi
if [[ -n "$BUNDLE_QEMU" ]]; then
    PYI_ARGS+=(--add-binary "$BUNDLE_QEMU:qemu/qemu-system-riscv32")
fi
PYI_ARGS+=("${BINDING_ARGS[@]}")
PYI_ARGS+=("$ENTRY")

if [[ "$DRY_RUN" == 1 ]]; then
    printf 'Platform: Linux %s\n' "$uname_m"
    printf 'Python:   %s\n' "$("$PYTHON" --version 2>&1)"
    printf 'Build command:\n  %q' "$BUILD_PY"
    printf ' %q' -m PyInstaller "${PYI_ARGS[@]}"
    printf '\n'
    exit 0
fi

echo "Building $APP_NAME ($([[ "$ONEDIR" == 1 ]] && echo onedir || echo onefile))"
if [[ -n "$BUNDLE_QEMU" ]]; then
    echo "Bundling QEMU: $BUNDLE_QEMU"
fi
mkdir -p -- "$DIST_DIR" "$WORK_DIR"
rm -rf -- "$DIST_DIR/$APP_NAME"
"$BUILD_PY" -m PyInstaller "${PYI_ARGS[@]}"

if [[ -n "$BUNDLE_QEMU" ]]; then
    analysis_toc="$WORK_DIR/$APP_NAME/Analysis-00.toc"
    if [[ -f "$analysis_toc" ]]; then
        if grep -q "qemu-system-riscv32" "$analysis_toc"; then
            echo "Verified bundled QEMU in PyInstaller analysis."
        else
            echo "warning: bundled QEMU not found in $analysis_toc" >&2
        fi
    fi
fi

if [[ "$ONEDIR" == 1 ]]; then
    EXE="$DIST_DIR/$APP_NAME/$APP_NAME"
else
    EXE="$DIST_DIR/$APP_NAME"
fi
[[ -x "$EXE" ]] || die "build did not produce an executable at $EXE"

echo
echo "Executable: $EXE"
if command -v file >/dev/null 2>&1; then
    file "$EXE"
fi
if command -v du >/dev/null 2>&1; then
    du -h "$EXE"
fi
if command -v sha256sum >/dev/null 2>&1; then
    sha256sum "$EXE"
fi

if [[ "$SMOKE" == 1 ]]; then
    echo "Running smoke test: $EXE --help"
    if ! QT_QPA_PLATFORM=offscreen "$EXE" --help >/dev/null; then
        die "smoke test failed: $EXE --help"
    fi
    if [[ -n "$BUNDLE_QEMU" ]]; then
        if ! QT_QPA_PLATFORM=offscreen "$EXE" --check-bundled-qemu >/dev/null; then
            die "bundled QEMU check failed: $EXE --check-bundled-qemu"
        fi
        echo "Bundled QEMU check passed."
    fi
    echo "Smoke test passed."
fi

echo
if [[ -n "$BUNDLE_QEMU" ]]; then
    echo "Done. qemu-system-riscv32 is bundled; set TASMAN_QEMU to override it."
else
    echo "Done. The executable still needs a qemu-system-riscv32 with tasman_emu."
fi
