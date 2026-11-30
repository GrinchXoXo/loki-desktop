# One-time setup for building and running Loki Voice for OBS.
# Default (light): installs OBS Studio if missing and sets up the engine. The plugin itself
# is built on GitHub Actions (.github/workflows/obs-plugin.yml) - no Visual Studio needed.
# -BuildLocally: also installs VS 2022 C++ Build Tools (~3-6 GB) + CMake and builds here.
#   Right-click PowerShell > Run as administrator, then:
#   cd "C:\Users\HomePC\Desktop\Voice Cloning\loki-desktop"
#   powershell -ExecutionPolicy Bypass -File tools\install-obs-prereqs.ps1
param([switch]$BuildLocally)
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
function Have($cmd) { [bool](Get-Command $cmd -ErrorAction SilentlyContinue) }
function Refresh-Path { $env:Path = [Environment]::GetEnvironmentVariable("Path","Machine") + ";" + [Environment]::GetEnvironmentVariable("Path","User") }
if (-not (Have winget)) { throw "winget missing. Install 'App Installer' from the Microsoft Store, then run this again." }

if ($BuildLocally) {
$vswhere = "${env:ProgramFiles(x86)}\Microsoft Visual Studio\Installer\vswhere.exe"
$vc = if (Test-Path $vswhere) { & $vswhere -latest -products * -requires Microsoft.VisualStudio.Component.VC.Tools.x86.x64 -property installationPath } else { $null }
if ($vc) { Write-Host "== C++ build tools already installed: $vc" -ForegroundColor Green }
else {
    Write-Host "== Installing Visual Studio 2022 C++ Build Tools (about 3-6 GB, 10-30 min)" -ForegroundColor Cyan
    winget install --id Microsoft.VisualStudio.2022.BuildTools -e --accept-source-agreements --accept-package-agreements `
        --override "--wait --passive --norestart --add Microsoft.VisualStudio.Workload.VCTools --includeRecommended"
}

Refresh-Path
if (Have cmake) { Write-Host "== CMake already installed: $((cmake --version)[0])" -ForegroundColor Green }
else {
    Write-Host "== Installing CMake" -ForegroundColor Cyan
    winget install --id Kitware.CMake -e --accept-source-agreements --accept-package-agreements
    Refresh-Path
}

}

if (Test-Path "$env:ProgramFiles\obs-studio\bin\64bit\obs64.exe") { Write-Host "== OBS Studio already installed" -ForegroundColor Green }
else {
    Write-Host "== Installing OBS Studio" -ForegroundColor Cyan
    winget install --id OBSProject.OBSStudio -e --accept-source-agreements --accept-package-agreements
}

Write-Host "== Engine setup" -ForegroundColor Cyan
& powershell -ExecutionPolicy Bypass -File (Join-Path $root "tools\setup-engine.ps1")
if ($LASTEXITCODE -ne 0) { throw "Engine setup failed" }

if ($BuildLocally) {
Write-Host "== Building the plugin" -ForegroundColor Cyan
& powershell -ExecutionPolicy Bypass -File (Join-Path $root "obs\tools\build.ps1")
if ($LASTEXITCODE -ne 0) { throw "Plugin build failed" }
& powershell -ExecutionPolicy Bypass -File (Join-Path $root "obs\tools\install.ps1")
if ($LASTEXITCODE -ne 0) { throw "Plugin install failed" }

} else {
    Write-Host "== Plugin: download the built DLL from GitHub Actions, then run obs\tools\install.ps1 -FromZip <zip>" -ForegroundColor Yellow
}
Write-Host "`nAll set. Next: .\tools\loki.ps1 signin (once), then .\tools\loki.ps1 obs, then open OBS." -ForegroundColor Green
