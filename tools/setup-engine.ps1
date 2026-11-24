# Loki Desktop engine: one-time setup + self-test (no admin needed).
#   cd "C:\Users\HomePC\Desktop\Voice Cloning\loki-desktop"
#   powershell -ExecutionPolicy Bypass -File tools\setup-engine.ps1
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
Set-Location $root
$venv = Join-Path $root "engine\.venv"
if (-not (Test-Path "$venv\Scripts\python.exe")) {
    Write-Host "== Creating venv (Python 3.11)" -ForegroundColor Cyan
    py -3.11 -m venv $venv 2>$null
    if (-not (Test-Path "$venv\Scripts\python.exe")) { python -m venv $venv }
}
$py = "$venv\Scripts\python.exe"
Write-Host "== Installing packages" -ForegroundColor Cyan
& $py -m pip install --quiet --upgrade pip
& $py -m pip install --quiet -r engine\requirements-dev.txt
& $py -m pip install --quiet -e engine
Write-Host "== Client config" -ForegroundColor Cyan
if (-not (Test-Path "$env:LOCALAPPDATA\Loki\client.json")) { & $py tools\import-client-config.py } else { Write-Host "client.json already present" }
Write-Host "== Unit tests" -ForegroundColor Cyan
Push-Location engine; & $py -m pytest -q; $t = $LASTEXITCODE; Pop-Location
if ($t -ne 0) { throw "Unit tests failed" }
Write-Host "== Audio devices" -ForegroundColor Cyan
& $py -m loki_engine devices
Write-Host "`nSetup done. Next:  .\tools\loki.ps1 signin" -ForegroundColor Green
