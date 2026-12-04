#!/usr/bin/env bash
# SPDX-License-Identifier: GPL-2.0-or-later
#
# Assemble a portable Windows GUI executable without PyInstaller.
#
# The payload is:
#   python/  official Windows embeddable Python
#   app/     Tasman GUI Python sources
#   qemu/    qemu-system-riscv32.exe and its MinGW DLLs
#
# 7-Zip's 7zSD.sfx module extracts the payload and starts pythonw.exe.
# This runs entirely on Linux using Windows wheels downloaded ahead of time.
set -euo pipefail

ROOT="$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/../.." && pwd -P)"
GUI_DIR="$ROOT/tools/tasman-gui"
QEMU_BUNDLE="$ROOT/build-windows/qemu-bundle"
OUTPUT="$ROOT/artifacts/tasman-gui-windows-x64.exe"
PYTHON_DIR="/opt/windows-python"
WHEEL_DIR="/opt/windows-wheels"
SFX="/opt/7z-extra/7zSD.sfx"
STAGE_DIR="$ROOT/build-windows/portable"

die() {
    printf 'error: %s\n' "$*" >&2
    exit 1
}

usage() {
    cat <<EOF
Usage: $(basename "$0") [options]

Options:
  --qemu-bundle DIR   QEMU bundle directory (default: build-windows/qemu-bundle)
  --output FILE       Output exe (default: artifacts/tasman-gui-windows-x64.exe)
  --python-dir DIR    Windows embeddable Python (default: /opt/windows-python)
  --wheel-dir DIR     Windows wheels (default: /opt/windows-wheels)
  --sfx FILE          7zSD.sfx module (default: /opt/7z-extra/7zSD.sfx)
  --stage-dir DIR     Staging directory (default: build-windows/portable)
  -h, --help          Show this help
EOF
}

while [[ $# -gt 0 ]]; do
    case "$1" in
        --qemu-bundle)
            [[ $# -ge 2 ]] || die "--qemu-bundle requires a path"
            QEMU_BUNDLE="$2"
            shift
            ;;
        --output)
            [[ $# -ge 2 ]] || die "--output requires a path"
            OUTPUT="$2"
            shift
            ;;
        --python-dir)
            [[ $# -ge 2 ]] || die "--python-dir requires a path"
            PYTHON_DIR="$2"
            shift
            ;;
        --wheel-dir)
            [[ $# -ge 2 ]] || die "--wheel-dir requires a path"
            WHEEL_DIR="$2"
            shift
            ;;
        --sfx)
            [[ $# -ge 2 ]] || die "--sfx requires a path"
            SFX="$2"
            shift
            ;;
        --stage-dir)
            [[ $# -ge 2 ]] || die "--stage-dir requires a path"
            STAGE_DIR="$2"
            shift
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

[[ "$(uname -s)" == "Linux" ]] || die "this packaging step must run on Linux"
[[ -d "$QEMU_BUNDLE" ]] || die "QEMU bundle not found: $QEMU_BUNDLE"
[[ -f "$QEMU_BUNDLE/qemu-system-riscv32.exe" ]] || \
    die "qemu-system-riscv32.exe not found in $QEMU_BUNDLE"
[[ -x "$PYTHON_DIR/pythonw.exe" || -f "$PYTHON_DIR/pythonw.exe" ]] || \
    die "Windows pythonw.exe not found in $PYTHON_DIR"
[[ -d "$WHEEL_DIR" ]] || die "Windows wheel directory not found: $WHEEL_DIR"
[[ -f "$SFX" ]] || die "7zSD.sfx not found: $SFX"

SEVENZ=""
for candidate in 7z 7za 7zz; do
    if command -v "$candidate" >/dev/null 2>&1; then
        SEVENZ="$candidate"
        break
    fi
done
[[ -n "$SEVENZ" ]] || die "7-Zip command not found (7z/7za/7zz)"
command -v unzip >/dev/null 2>&1 || die "unzip not found"

STAGE_DIR="$(realpath -m -- "$STAGE_DIR")"
OUTPUT="$(realpath -m -- "$OUTPUT")"
[[ -n "$STAGE_DIR" && "$STAGE_DIR" != "/" ]] || die "unsafe stage directory"
[[ -n "$OUTPUT" && "$OUTPUT" != "/" ]] || die "unsafe output path"
rm -rf -- "$STAGE_DIR"
mkdir -p "$STAGE_DIR/python" "$STAGE_DIR/app" "$STAGE_DIR/qemu"
mkdir -p "$(dirname "$OUTPUT")"
rm -f -- "$STAGE_DIR.7z" "$STAGE_DIR.sfx-config.txt"

echo "Copying Windows Python..."
cp -a "$PYTHON_DIR/." "$STAGE_DIR/python/"

if [[ -d /opt/vc-redist ]]; then
    find /opt/vc-redist -type f -name '*.dll' \
        -exec cp -n {} "$STAGE_DIR/python"/ \; 2>/dev/null || true
fi

pth="$(find "$STAGE_DIR/python" -maxdepth 1 -name 'python*._pth' -print -quit)"
[[ -n "$pth" ]] || die "python*._pth not found in $PYTHON_DIR"
sed -i 's/\r$//' "$pth"
sed -i 's/^#import site$/import site/' "$pth"
sed -i '/^Lib\\site-packages$/d' "$pth"
if grep -qxF 'import site' "$pth"; then
    sed -i '/^import site$/i Lib\\site-packages' "$pth"
else
    printf 'Lib\\site-packages\nimport site\n' >> "$pth"
fi

echo "Extracting Windows PySide6 wheels..."
site="$STAGE_DIR/python/Lib/site-packages"
mkdir -p "$site"
for wheel in "$WHEEL_DIR"/*.whl; do
    [[ -f "$wheel" ]] || continue
    unzip -q -o "$wheel" -d "$site"
done
[[ -d "$site/PySide6" ]] || die "PySide6 was not extracted into $site"
[[ -d "$site/shiboken6" ]] || die "shiboken6 was not extracted into $site"

echo "Copying GUI sources and QEMU..."
cp "$GUI_DIR/tasman-gui.py" "$STAGE_DIR/app/"
cp -R "$GUI_DIR/tasman_gui" "$STAGE_DIR/app/"
cp -a "$QEMU_BUNDLE/." "$STAGE_DIR/qemu/"
[[ -f "$STAGE_DIR/qemu/qemu-system-riscv32.exe" ]] || \
    die "QEMU executable missing from staging"

find "$STAGE_DIR" -type d -name __pycache__ -prune -exec rm -rf {} +
find "$STAGE_DIR" -type f -name '*.pyc' -delete

echo "Creating 7-Zip payload..."
payload="$STAGE_DIR.7z"
(
    cd "$STAGE_DIR"
    "$SEVENZ" a -t7z -mx=9 "$payload" . >/dev/null
)
[[ -f "$payload" ]] || die "failed to create $payload"

config="$STAGE_DIR.sfx-config.txt"
cat > "$config" <<'EOF'
;!@Install@!UTF-8!
Title="Tasman Emulator GUI"
RunProgram="python\pythonw.exe app\tasman-gui.py"
;!@InstallEnd@!
EOF

echo "Creating self-extracting executable..."
cat "$SFX" "$config" "$payload" > "$OUTPUT"
chmod 0755 "$OUTPUT"

if command -v file >/dev/null 2>&1; then
    file "$OUTPUT"
fi
[[ "$(head -c 2 "$OUTPUT")" == "MZ" ]] || die "output is not a Windows PE file"

# Structural checks; the executable itself must be tested on Windows.
# Capture the listing first: with pipefail, `7za l | grep -q` can make 7za
# exit 141 when grep stops reading early on the large archive.
listing="$("$SEVENZ" l "$payload")"
grep -q 'qemu/qemu-system-riscv32.exe' <<<"$listing" || \
    die "QEMU missing from payload"
grep -q 'python/pythonw.exe' <<<"$listing" || \
    die "pythonw.exe missing from payload"
grep -q 'app/tasman-gui.py' <<<"$listing" || \
    die "GUI entry point missing from payload"
grep -q 'PySide6' <<<"$listing" || \
    die "PySide6 missing from payload"

echo "Windows GUI executable: $OUTPUT"
ls -lh "$OUTPUT"
