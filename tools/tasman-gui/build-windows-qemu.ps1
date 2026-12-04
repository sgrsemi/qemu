# SPDX-License-Identifier: GPL-2.0-or-later
<#
.SYNOPSIS
Build qemu-system-riscv32.exe for Windows 11 with MSYS2/MinGW64.

.DESCRIPTION
Builds an out-of-tree riscv32-softmmu QEMU under MSYS2 and creates
build-windows/qemu-bundle containing the executable plus the MinGW DLLs it
needs. That directory is consumed by pack-windows-x64.ps1.

The machine must have MSYS2 (default C:\msys64, override with -MsysRoot or
MSYS2_ROOT). -InstallDeps runs pacman and therefore needs access to the MSYS2
package repositories; omit it if the build packages are preinstalled.

.PARAMETER SubprojectsArchive
Optional path to the subprojects.tar.xz archive from the internal GitLab
package registry. It is extracted into the source tree before configure.
#>
[CmdletBinding()]
param(
    [string]$SourceDir = "",
    [string]$BuildDir = "",
    [string]$MsysRoot = "",
    [string]$SubprojectsArchive = "",
    [switch]$InstallDeps,
    [switch]$Clean,
    [int]$Jobs = 0
)

$ErrorActionPreference = "Stop"

function Invoke-Checked {
    param(
        [scriptblock]$Command,
        [string]$Description
    )
    & $Command
    if ($LASTEXITCODE -ne 0) {
        throw "$Description failed with exit code $LASTEXITCODE"
    }
}

if ([Environment]::OSVersion.Platform -ne [System.PlatformID]::Win32NT) {
    throw "This script builds Windows executables and must run on Windows."
}
if (-not [Environment]::Is64BitOperatingSystem) {
    throw "A 64-bit Windows host is required."
}
if (-not $SourceDir) {
    $SourceDir = (Resolve-Path (Join-Path $PSScriptRoot "..\..")).Path
}
$SourceDir = (Resolve-Path $SourceDir).Path
if (-not $BuildDir) {
    $BuildDir = Join-Path $SourceDir "build-windows"
}
if (-not $MsysRoot) {
    if ($env:MSYS2_ROOT) {
        $MsysRoot = $env:MSYS2_ROOT
    } else {
        $MsysRoot = "C:\msys64"
    }
}
$MsysRoot = $MsysRoot.Replace("/", "\").TrimEnd([System.IO.Path]::DirectorySeparatorChar)
$bash = Join-Path $MsysRoot "usr\bin\bash.exe"
if (-not (Test-Path $bash)) {
    throw "MSYS2 bash not found at '$bash'. Install MSYS2 or pass -MsysRoot."
}
$mingwBin = Join-Path $MsysRoot "mingw64\bin"
if (-not (Test-Path (Join-Path $mingwBin "gcc.exe"))) {
    throw "MinGW64 gcc not found in '$mingwBin'. Run with -InstallDeps or install the packages."
}

$env:MSYSTEM = "MINGW64"
$env:CHERE_INVOKING = "yes"
$env:PATH = "$mingwBin;$MsysRoot\usr\bin;$env:PATH"

if ($InstallDeps) {
    Write-Host "Installing MSYS2 build packages..."
    $packages = @(
        "base-devel",
        "bison", "diffutils", "flex", "git", "grep", "make", "sed", "tar", "xz",
        "mingw-w64-x86_64-binutils",
        "mingw-w64-x86_64-gcc",
        "mingw-w64-x86_64-glib2",
        "mingw-w64-x86_64-pixman",
        "mingw-w64-x86_64-ninja",
        "mingw-w64-x86_64-pkgconf",
        "mingw-w64-x86_64-python",
        "mingw-w64-x86_64-zlib",
        "mingw-w64-x86_64-ntldd"
    )
    $packageArgs = $packages -join " "
    Invoke-Checked {
        & $bash -lc "pacman -Sy --noconfirm --needed $packageArgs"
    } "MSYS2 package installation"
}

$env:TASMAN_SOURCE = $SourceDir
$unixSource = (& $bash -lc 'cygpath -u "$TASMAN_SOURCE"').Trim()
if ($LASTEXITCODE -ne 0 -or -not $unixSource) {
    throw "Cannot convert the source directory to an MSYS2 path."
}
$env:TASMAN_SOURCE_UNIX = $unixSource

if ($SubprojectsArchive) {
    $archive = (Resolve-Path $SubprojectsArchive).Path
    $env:TASMAN_SUBPROJECTS = $archive
    $unixArchive = (& $bash -lc 'cygpath -u "$TASMAN_SUBPROJECTS"').Trim()
    if ($LASTEXITCODE -ne 0 -or -not $unixArchive) {
        throw "Cannot convert the subprojects archive path."
    }
    Write-Host "Extracting subprojects..."
    $env:TASMAN_ARCHIVE = $unixArchive
    Invoke-Checked {
        & $bash -lc 'tar -xf "$TASMAN_ARCHIVE" -C "$TASMAN_SOURCE_UNIX"'
    } "subprojects extraction"
}
if (-not (Test-Path (Join-Path $SourceDir "subprojects\dtc"))) {
    throw "subprojects/dtc is missing; pass -SubprojectsArchive or populate subprojects/."
}

if ($Clean -and (Test-Path $BuildDir)) {
    Remove-Item -Recurse -Force $BuildDir
}
New-Item -ItemType Directory -Force $BuildDir | Out-Null
$env:TASMAN_BUILD = $BuildDir
$unixBuild = (& $bash -lc 'cygpath -u "$TASMAN_BUILD"').Trim()
if ($LASTEXITCODE -ne 0 -or -not $unixBuild) {
    throw "Cannot convert the build directory to an MSYS2 path."
}
$env:TASMAN_SOURCE_UNIX = $unixSource
$env:TASMAN_BUILD_UNIX = $unixBuild
if ($Jobs -gt 0) {
    $env:TASMAN_JOBS = [string]$Jobs
} else {
    $env:TASMAN_JOBS = ""
}

Write-Host "Configuring QEMU for Windows..."
$configureScript = @'
set -e
cd "$TASMAN_BUILD_UNIX"
if [ -n "$TASMAN_JOBS" ]; then
    NINJA_JOBS="-j$TASMAN_JOBS"
else
    NINJA_JOBS=""
fi
"$TASMAN_SOURCE_UNIX/configure" \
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
ninja $NINJA_JOBS qemu-system-riscv32
'@
Invoke-Checked {
    & $bash -lc $configureScript
} "QEMU Windows build"

$exe = Join-Path $BuildDir "qemu-system-riscv32.exe"
if (-not (Test-Path $exe)) {
    throw "QEMU build did not produce $exe"
}

Write-Host "Checking the Windows QEMU executable..."
$env:PATH = "$mingwBin;$env:PATH"
$help = & $exe -M help 2>&1
$qemuExit = $LASTEXITCODE
$helpText = $help | Out-String
if ($qemuExit -ne 0 -or $helpText -notmatch "tasman_emu") {
    throw "The built QEMU does not list tasman_emu (exit $qemuExit): $helpText"
}

Write-Host "Collecting QEMU runtime DLLs..."
$bundle = Join-Path $BuildDir "qemu-bundle"
if (Test-Path $bundle) {
    Remove-Item -Recurse -Force $bundle
}
New-Item -ItemType Directory -Force $bundle | Out-Null
Copy-Item $exe (Join-Path $bundle "qemu-system-riscv32.exe")

$ntldd = Join-Path $mingwBin "ntldd.exe"
if (Test-Path $ntldd) {
    $lines = & $ntldd -R $exe 2>&1
    foreach ($line in $lines) {
        if ($line -match '=>\s+(.+?)\s+\(0x[0-9A-Fa-f]+\)') {
            $dependency = $matches[1].Trim()
            if ($dependency -like "/mingw64/*") {
                $dependency = Join-Path (Join-Path $MsysRoot "mingw64") (
                    $dependency.Substring("/mingw64/".Length).Replace("/", "\")
                )
            } elseif ($dependency -match '^/([a-zA-Z])/(.*)$') {
                $dependency = (& $bash -lc "cygpath -w '$dependency'").Trim()
            }
            $dependency = $dependency.Replace("/", "\")
            if ((Test-Path $dependency) -and
                $dependency.ToLower().StartsWith($MsysRoot.ToLower()) -and
                $dependency.ToLower().EndsWith(".dll")) {
                $destination = Join-Path $bundle (Split-Path $dependency -Leaf)
                if (-not (Test-Path $destination)) {
                    Copy-Item $dependency $destination
                }
            }
        }
    }
}
if (-not (Get-ChildItem $bundle -Filter *.dll -ErrorAction SilentlyContinue)) {
    Write-Host "ntldd produced no DLL list; copying all MinGW64 DLLs as a fallback."
    Copy-Item (Join-Path $mingwBin "*.dll") $bundle -Force
}

$env:PATH = "$bundle;$env:SystemRoot\System32;$env:SystemRoot"
$help = & (Join-Path $bundle "qemu-system-riscv32.exe") -M help 2>&1
$qemuExit = $LASTEXITCODE
$helpText = $help | Out-String
if ($qemuExit -ne 0 -or $helpText -notmatch "tasman_emu") {
    throw "The bundled QEMU cannot run with its DLLs (exit $qemuExit): $helpText"
}

Write-Host "Windows QEMU bundle: $bundle"
Get-ChildItem $bundle | Sort-Object Name | Format-Table Name, Length
