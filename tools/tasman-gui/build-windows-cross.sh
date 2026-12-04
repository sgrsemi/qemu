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

# QEMU is linked against Fedora's MinGW glib/pixman and the cross compiler's
# runtime DLLs.  Bundle every Windows DLL from the sysroot and MinGW runtime
# trees; the Windows package job verifies the result on its own.
echo "Collecting Windows DLLs..."
for directory in \
    "$SYSROOT/bin" \
    "$SYSROOT/lib" \
    "/usr/x86_64-w64-mingw32/lib" \
    "/usr/lib/gcc/x86_64-w64-mingw32"; do
    if [[ -d "$directory" ]]; then
        find "$directory" -type f -name '*.dll' \
            -exec cp -n {} "$BUNDLE_DIR"/ \; 2>/dev/null || true
    fi
done

if ! ls "$BUNDLE_DIR"/*.dll >/dev/null 2>&1; then
    die "no runtime DLLs were collected; check the MinGW sysroot"
fi

if command -v file >/dev/null 2>&1; then
    file "$BUNDLE_DIR/qemu-system-riscv32.exe"
fi
echo "Windows QEMU bundle: $BUNDLE_DIR"
ls -lh "$BUNDLE_DIR" | head
