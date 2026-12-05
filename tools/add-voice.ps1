# Add your own Loki voice from the PC (no phone app needed). Opens a guided window:
# record about a minute with your mic, or pick an audio file, then it uploads to your Loki account.
#   powershell -ExecutionPolicy Bypass -File tools\add-voice.ps1
$root = Split-Path -Parent $PSScriptRoot
$py = Join-Path $root "engine\.venv\Scripts\python.exe"
if (-not (Test-Path $py)) { Write-Host "Run tools\setup-engine.ps1 first." -ForegroundColor Yellow; Read-Host "Press Enter to close"; exit 1 }
$Host.UI.RawUI.WindowTitle = "Loki - Add a voice"
& $py -m loki_engine voice-add --obs @args
if ($LASTEXITCODE -eq 2) { Write-Host "`nIf it says you're not signed in, run:  .\tools\loki.ps1 signin" -ForegroundColor Yellow }
Read-Host "`nPress Enter to close"
