# Run the Loki engine CLI from the venv:  .\tools\loki.ps1 <command> [args]
#   .\tools\loki.ps1 devices | signin | whoami | voices | loopback | run --voice "Name" | obs [--voice "Name"] | voice-add
$root = Split-Path -Parent $PSScriptRoot
& (Join-Path $root "engine\.venv\Scripts\python.exe") -m loki_engine @args
exit $LASTEXITCODE
