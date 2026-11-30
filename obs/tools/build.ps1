# Build the Loki Voice OBS plugin (Windows x64, RelWithDebInfo).
#   powershell -ExecutionPolicy Bypass -File obs\tools\build.ps1
$ErrorActionPreference = "Stop"
$obs = Split-Path -Parent $PSScriptRoot
Set-Location $obs
if (-not (Get-Command cmake -ErrorAction SilentlyContinue)) { throw "CMake not found. Install CMake 3.28+ and reopen PowerShell." }
Write-Host "== Configure" -ForegroundColor Cyan
cmake --preset windows-x64
if ($LASTEXITCODE -ne 0) { throw "Configure failed" }
Write-Host "== Build" -ForegroundColor Cyan
cmake --build --preset windows-x64 --config RelWithDebInfo
if ($LASTEXITCODE -ne 0) { throw "Build failed" }
Write-Host "== Package" -ForegroundColor Cyan
cmake --install build_x64 --prefix release\RelWithDebInfo --config RelWithDebInfo
if ($LASTEXITCODE -ne 0) { throw "Install step failed" }
$dll = Get-ChildItem -Recurse release\RelWithDebInfo -Filter loki-voice-obs.dll | Select-Object -First 1
if (-not $dll) { throw "loki-voice-obs.dll not found under release\" }
Write-Host "`nBuilt: $($dll.FullName)" -ForegroundColor Green
Write-Host "Next:  powershell -ExecutionPolicy Bypass -File obs\tools\install.ps1"
