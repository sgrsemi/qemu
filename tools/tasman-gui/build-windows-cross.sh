#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-2.0-or-later
#
# Cross-build qemu-system-riscv32.exe for Windows from a Linux Fedora
# container.  The container must provide mingw64-gcc and the Windows glib,
# pixman, zlib, gettext, libiconv, pcre2 and libffi packages (see
# tests/docker/fedora42-win-builder.docker).
set -euo pipefail

ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd -P)"
BUILD_DIR="${1:-$ROOT/build-windows}"
BUNDLE_DIR="$BUILD_DIR/qemu-bundle"
CROSS_PREFIX="${CROSS_PREFIX:-x86_64-w64-mingw32-}"
SYSROOT="${MINGW_SYSROOT:-/usr/x86_64-w64-mingw32/sys-root/mingw}"
CROSS_FILE="${MINGW_CROSS_FILE:-/usr/share/mingw/toolchain-mingw64.meson}"
JOBS="${TASMAN_JOBS:-}"

die() {
    printf 'error: %s\n' "$*" >&2
    exit 1
}

[[ "$(uname -s)" == "Linux" ]] || die "this cross build must run on Linux"
[[ "$(uname -m)" == "x86_64" ]] || die "this cross build targets x86_64 Windows"
command -v "${CROSS_PREFIX}gcc" >/dev/null 2>&1 || \
    die "MinGW compiler not found: ${CROSS_PREFIX}gcc"
[[ -f "$CROSS_FILE" ]] || die "Meson cross file not found: $CROSS_FILE"
[[ -d "$SYSROOT" ]] || die "MinGW sysroot not found: $SYSROOT"
[[ -f "$ROOT/configure" ]] || die "QEMU configure not found under $ROOT"
[[ -n "$BUILD_DIR" && "$BUILD_DIR" != "/" ]] || \
    die "unsafe build directory"
[[ -d "$ROOT/subprojects/dtc" ]] || \
    die "subprojects/dtc is missing; extract subprojects.tar.xz into the source tree"

if [[ -f "$BUILD_DIR/build.ninja" ]]; then
    echo "Reusing configured build directory $BUILD_DIR"
else
    mkdir -p "$BUILD_DIR"
    (
        cd "$BUILD_DIR"
        echo "Configuring QEMU for Windows..."
        export MESON_OPTS="--cross-file=$CROSS_FILE"
        export PKG_CONFIG_LIBDIR="$SYSROOT/lib/pkgconfig"
        export PKG_CONFIG_PATH="$SYSROOT/lib/pkgconfig"
        "$ROOT/configure" \
            --cross-prefix="$CROSS_PREFIX" \
            --target-list=riscv32-softmmu \
            --disable-docs \
            --disable-werror \
            --disable-download \
            --enable-fdt=internal \
            --disable-tools \
            --disable-guest-agent \
            --disable-plugins \
            --disable-capstone \
            --disable-slirp \
            --disable-gtk \
            --disable-sdl \
            --disable-vnc \
            --disable-spice \
            --disable-opengl \
            --disable-virglrenderer \
            --disable-curl \
            --disable-gnutls \
            --disable-nettle \
            --disable-libssh \
            --disable-usb-redir
    )
fi

echo "Building qemu-system-riscv32.exe..."
if [[ -n "$JOBS" ]]; then
    ninja -C "$BUILD_DIR" -j "$JOBS" qemu-system-riscv32.exe
else
    ninja -C "$BUILD_DIR" qemu-system-riscv32.exe
fi

EXE="$BUILD_DIR/qemu-system-riscv32.exe"
[[ -f "$EXE" ]] || die "build did not produce $EXE"

rm -rf "$BUNDLE_DIR"
mkdir -p "$BUNDLE_DIR"
cp "$EXE" "$BUNDLE_DIR/qemu-system-riscv32.exe"

# Collect only the DLLs QEMU actually imports, recursively.  Copying every
# DLL from the MinGW sysroot produces a >100 MiB artifact and drags in
# unrelated gettext tools.
OBJDUMP="${CROSS_PREFIX}objdump"
command -v "$OBJDUMP" >/dev/null 2>&1 || \
    die "MinGW objdump not found: $OBJDUMP"
echo "Collecting Windows DLLs..."
python3 - "$BUNDLE_DIR/qemu-system-riscv32.exe" "$BUNDLE_DIR" \
    "$SYSROOT" "$OBJDUMP" <<'PY'
import shutil
import subprocess
import sys
from pathlib import Path

exe = Path(sys.argv[1])
bundle = Path(sys.argv[2])
sysroot = Path(sys.argv[3])
objdump = sys.argv[4]

search_roots = [
    sysroot / "bin",
    Path("/usr/x86_64-w64-mingw32/lib"),
    Path("/usr/lib/gcc/x86_64-w64-mingw32"),
]
by_name = {}
for root in search_roots:
    if not root.is_dir():
        continue
    for path in root.rglob("*"):
        if path.is_file() and path.suffix.lower() == ".dll":
            by_name.setdefault(path.name.lower(), path)

queue = [exe]
seen = set()
while queue:
    current = queue.pop()
    try:
        output = subprocess.check_output(
            [objdump, "-p", str(current)],
            text=True,
            errors="replace",
            stderr=subprocess.DEVNULL,
        )
    except (OSError, subprocess.CalledProcessError):
        continue
    for line in output.splitlines():
        marker = "DLL Name:"
        if marker not in line:
            continue
        name = line.split(marker, 1)[1].strip()
        key = name.lower()
        if not name or key in seen:
            continue
        source = by_name.get(key)
        if source is None:
            # Windows system DLL; it is supplied by the target OS.
            continue
        destination = bundle / source.name
        if not destination.exists():
            shutil.copy2(source, destination)
        seen.add(key)
        queue.append(destination)

if not seen:
    print("error: no QEMU runtime DLLs were found", file=sys.stderr)
    raise SystemExit(1)
print(f"Collected {len(seen)} runtime DLLs")
PY

if ! ls "$BUNDLE_DIR"/*.dll >/dev/null 2>&1; then
    die "no runtime DLLs were collected; check the MinGW sysroot"
fi

if command -v file >/dev/null 2>&1; then
    file "$BUNDLE_DIR/qemu-system-riscv32.exe"
fi
echo "Windows QEMU bundle: $BUNDLE_DIR"
ls -lh "$BUNDLE_DIR" | head
