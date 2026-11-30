# Copy the built plugin into OBS. Close OBS first.
#   powershell -ExecutionPolicy Bypass -File obs\tools\install.ps1 [-FromZip <artifact.zip>] [-ObsDir "C:\Program Files\obs-studio"]
# -FromZip: the "loki-voice-obs-windows" zip downloaded from the GitHub Actions run (no local build needed).
param([string]$FromZip = "", [string]$ObsDir = "$env:ProgramFiles\obs-studio")
$ErrorActionPreference = "Stop"
$obs = Split-Path -Parent $PSScriptRoot
$rel = Join-Path $obs "release\RelWithDebInfo"
if ($FromZip) {
    if (-not (Test-Path $FromZip)) { throw "Zip not found: $FromZip" }
    $rel = Join-Path $env:TEMP "loki-voice-obs-artifact"
    if (Test-Path $rel) { Remove-Item -Recurse -Force $rel }
    Expand-Archive $FromZip -DestinationPath $rel
}
$dll = Get-ChildItem -Recurse $rel -Filter loki-voice-obs.dll -ErrorAction SilentlyContinue | Select-Object -First 1
if (-not $dll) { throw "No loki-voice-obs.dll found. Build first (obs\tools\build.ps1) or pass -FromZip." }
if (-not (Test-Path "$ObsDir\bin\64bit\obs64.exe")) { throw "OBS not found at $ObsDir. Pass -ObsDir." }
if (Get-Process obs64 -ErrorAction SilentlyContinue) { throw "Close OBS first." }
$pluginDir = Join-Path $ObsDir "obs-plugins\64bit"
$dataDir = Join-Path $ObsDir "data\obs-plugins\loki-voice-obs"
New-Item -ItemType Directory -Force $pluginDir, $dataDir | Out-Null
Copy-Item $dll.FullName $pluginDir -Force
$pdb = [IO.Path]::ChangeExtension($dll.FullName, ".pdb")
if (Test-Path $pdb) { Copy-Item $pdb $pluginDir -Force }
$data = Get-ChildItem -Recurse -Directory $rel -Filter data | Select-Object -First 1
if ($data) { Copy-Item "$($data.FullName)\*" $dataDir -Recurse -Force } else { Copy-Item (Join-Path $obs "data\*") $dataDir -Recurse -Force }
Write-Host "Installed to $pluginDir" -ForegroundColor Green
Write-Host "Start the engine (.\tools\loki.ps1 obs), then open OBS and add the 'Loki Voice' filter to your mic."
