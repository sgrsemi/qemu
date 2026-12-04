# SPDX-License-Identifier: GPL-2.0-or-later
<#
.SYNOPSIS
Pack the Tasman GUI into a Windows 11 x64 executable with PyInstaller.

.DESCRIPTION
Creates dist\tasman-gui.exe (or dist\tasman-gui\tasman-gui.exe with -OneDir).
The optional -BundleQemuDir points to build-windows/qemu-bundle produced by
build-windows-qemu.ps1; every file in it (qemu-system-riscv32.exe and its
MinGW DLLs) is added to the GUI bundle under qemu\.

The script creates .venv-pack and installs PySide6/PyInstaller unless
-NoVenv is used. -WheelDir enables an offline installation from local wheels.
The build image/toolchain is otherwise expected to be prepared on the runner.
#>
[CmdletBinding()]
param(
    [string]$BundleQemuDir = "",
    [string]$WheelDir = "",
    [string]$Python = "",
    [string]$DistDir = "",
    [string]$WorkDir = "",
    [switch]$NoVenv,
    [switch]$RecreateVenv,
    [switch]$OneDir,
    [switch]$Console,
    [switch]$NoSmoke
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

function Test-PeX64 {
    param([string]$Path)
    $stream = [System.IO.File]::OpenRead($Path)
    try {
        $reader = New-Object System.IO.BinaryReader($stream)
        if ($reader.ReadUInt16() -ne 0x5A4D) { return $false }
        $stream.Position = 0x3C
        $peOffset = $reader.ReadInt32()
        if ($peOffset -lt 0 -or ($peOffset + 6) -gt $stream.Length) {
            return $false
        }
        $stream.Position = $peOffset
        if ($reader.ReadUInt32() -ne 0x00004550) { return $false }
        return ($reader.ReadUInt16() -eq 0x8664)
    } finally {
        $stream.Dispose()
    }
}

function Invoke-GuiExecutable {
    param(
        [string]$Path,
        [string]$Arguments
    )
    $process = Start-Process -FilePath $Path -ArgumentList $Arguments `
        -Wait -PassThru -WindowStyle Hidden
    return $process.ExitCode
}

if ([Environment]::OSVersion.Platform -ne [System.PlatformID]::Win32NT) {
    throw "This script packages a Windows executable and must run on Windows."
}
if (-not $Python) {
    if ($env:TASMAN_WINDOWS_PYTHON) {
        $Python = $env:TASMAN_WINDOWS_PYTHON
    } else {
        $Python = "python"
    }
}
if (-not $WheelDir -and $env:TASMAN_WINDOWS_WHEEL_DIR) {
    $WheelDir = $env:TASMAN_WINDOWS_WHEEL_DIR
}

$Root = (Resolve-Path $PSScriptRoot).Path
$Entry = Join-Path $Root "tasman-gui.py"
$Requirements = Join-Path $Root "requirements-build.txt"
if (-not (Test-Path $Entry)) { throw "Entry point not found: $Entry" }
if (-not (Test-Path $Requirements)) { throw "Requirements not found: $Requirements" }

$pythonCommand = Get-Command $Python -ErrorAction SilentlyContinue
if (-not $pythonCommand) { throw "Python interpreter not found: $Python" }
& $Python -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 10) else 1)"
if ($LASTEXITCODE -ne 0) { throw "$Python must be Python 3.10 or newer" }
& $Python -c "import sys; raise SystemExit(0 if sys.maxsize > 2**32 else 1)"
if ($LASTEXITCODE -ne 0) { throw "$Python must be a 64-bit interpreter" }

$dependencyCheck = "import importlib.util as u; raise SystemExit(0 if (u.find_spec('PyInstaller') and (u.find_spec('PySide6') or u.find_spec('PyQt6'))) else 1)"

if (-not $NoVenv) {
    $Venv = Join-Path $Root ".venv-pack"
    $VenvPython = Join-Path $Venv "Scripts\python.exe"
    if ($RecreateVenv -and (Test-Path $Venv)) {
        Remove-Item -Recurse -Force $Venv
    }
    if (-not (Test-Path $VenvPython)) {
        Write-Host "Creating virtualenv in $Venv"
        Invoke-Checked { & $Python -m venv $Venv } "virtualenv creation"
    }
    $BuildPython = $VenvPython
    & $BuildPython -c $dependencyCheck
    if ($LASTEXITCODE -ne 0) {
        if ($WheelDir) {
            $wheelPath = (Resolve-Path $WheelDir).Path
            Write-Host "Installing build dependencies from $wheelPath"
            Invoke-Checked {
                & $BuildPython -m pip install --no-index --find-links $wheelPath -r $Requirements
            } "offline dependency installation"
        } else {
            Write-Host "Installing build dependencies (PyInstaller + Qt binding)"
            Invoke-Checked {
                & $BuildPython -m pip install -r $Requirements
            } "dependency installation"
        }
    }
} else {
    $BuildPython = $Python
    & $BuildPython -c $dependencyCheck
    if ($LASTEXITCODE -ne 0) {
        throw "PyInstaller and PySide6/PyQt6 are required in $Python; use -WheelDir or a prepared runner."
    }
}

& $BuildPython -c $dependencyCheck
if ($LASTEXITCODE -ne 0) {
    throw "PyInstaller and PySide6/PyQt6 are still missing in $BuildPython"
}

$bindingArgs = @()
& $BuildPython -c "import importlib.util as u; raise SystemExit(0 if u.find_spec('PySide6') else 1)"
if ($LASTEXITCODE -eq 0) {
    $bindingArgs = @("--exclude-module", "PyQt6", "--exclude-module", "PyQt5")
} else {
    & $BuildPython -c "import importlib.util as u; raise SystemExit(0 if u.find_spec('PyQt6') else 1)"
    if ($LASTEXITCODE -eq 0) {
        $bindingArgs = @("--exclude-module", "PySide6", "--exclude-module", "PyQt5")
    } else {
        throw "No Qt 6 binding found in $BuildPython"
    }
}

$qemuFiles = @()
if ($BundleQemuDir) {
    $bundlePath = (Resolve-Path $BundleQemuDir).Path
    $qemuExe = Join-Path $bundlePath "qemu-system-riscv32.exe"
    if (-not (Test-Path $qemuExe)) {
        throw "qemu-system-riscv32.exe not found in $bundlePath"
    }
    if (-not (Test-PeX64 $qemuExe)) {
        throw "Bundled QEMU is not a Windows x64 PE executable: $qemuExe"
    }
    Write-Host "Checking bundled QEMU with its DLLs..."
    $oldPath = $env:PATH
    $env:PATH = "$bundlePath;$env:SystemRoot\System32;$env:SystemRoot"
    try {
        $help = & $qemuExe -M help 2>&1
        $qemuExit = $LASTEXITCODE
        $helpText = $help | Out-String
    } finally {
        $env:PATH = $oldPath
    }
    if ($qemuExit -ne 0 -or $helpText -notmatch "tasman_emu") {
        throw "Bundled QEMU cannot run (exit $qemuExit): $helpText"
    }
    $qemuFiles = @(Get-ChildItem $bundlePath -File)
    if (-not $qemuFiles) { throw "QEMU bundle directory is empty: $bundlePath" }
}

if (-not $DistDir) { $DistDir = Join-Path $Root "dist" }
if (-not $WorkDir) { $WorkDir = Join-Path $Root "build" }
$DistDir = [System.IO.Path]::GetFullPath($DistDir)
$WorkDir = [System.IO.Path]::GetFullPath($WorkDir)
if ($DistDir -eq [System.IO.Path]::GetPathRoot($DistDir)) {
    throw "Refusing to use a drive root as the output directory."
}
New-Item -ItemType Directory -Force -Path $DistDir | Out-Null
New-Item -ItemType Directory -Force -Path $WorkDir | Out-Null

if ($OneDir) {
    $outExe = Join-Path $DistDir "tasman-gui\tasman-gui.exe"
    $outDir = Join-Path $DistDir "tasman-gui"
    if (Test-Path $outDir) { Remove-Item -Recurse -Force $outDir }
} else {
    $outExe = Join-Path $DistDir "tasman-gui.exe"
    if (Test-Path $outExe) { Remove-Item -Force $outExe }
}

$pyiArgs = @(
    "--noconfirm",
    "--clean",
    "--log-level", "INFO",
    "--name", "tasman-gui",
    "--paths", $Root,
    "--collect-submodules", "tasman_gui",
    "--distpath", $DistDir,
    "--workpath", $WorkDir,
    "--specpath", $WorkDir
)
if ($OneDir) {
    $pyiArgs += "--onedir"
} else {
    $pyiArgs += "--onefile"
}
if (-not $Console) {
    $pyiArgs += "--windowed"
}
$pyiArgs += $bindingArgs
foreach ($file in $qemuFiles) {
    $pyiArgs += @("--add-binary", "$($file.FullName);qemu\$($file.Name)")
}
$pyiArgs += $Entry

Write-Host "Building tasman-gui.exe..."
Invoke-Checked {
    & $BuildPython -m PyInstaller @pyiArgs
} "PyInstaller build"

if (-not (Test-Path $outExe)) {
    throw "PyInstaller did not produce $outExe"
}
Write-Host "Executable: $outExe"
Get-Item $outExe | Format-List FullName, Length

if (-not $NoSmoke) {
    $env:QT_QPA_PLATFORM = "offscreen"
    Write-Host "Running GUI startup check..."
    $code = Invoke-GuiExecutable $outExe "--startup-check"
    if ($code -ne 0) { throw "GUI startup check failed with exit code $code" }
    if ($qemuFiles.Count -gt 0) {
        Write-Host "Checking bundled QEMU detection..."
        $code = Invoke-GuiExecutable $outExe "--check-bundled-qemu"
        if ($code -ne 0) {
            throw "Bundled QEMU detection failed with exit code $code"
        }
    }
    Write-Host "Smoke test passed."
}

$hash = (Get-FileHash $outExe -Algorithm SHA256).Hash.ToLower()
Write-Host ("SHA256: {0}" -f $hash)
