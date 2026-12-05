# Desktop + Start menu shortcuts: "Loki for OBS" (starts the engine) and "Loki - Add a voice".
#   powershell -ExecutionPolicy Bypass -File tools\make-shortcuts.ps1
$root = Split-Path -Parent $PSScriptRoot
$ps = "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe"
$shell = New-Object -ComObject WScript.Shell
$targets = @(
    @{ Name = "Loki for OBS";        Args = "-NoExit -ExecutionPolicy Bypass -File `"$root\tools\loki.ps1`" obs" },
    @{ Name = "Loki - Add a voice";  Args = "-ExecutionPolicy Bypass -File `"$root\tools\add-voice.ps1`"" }
)
$dirs = @([Environment]::GetFolderPath("Desktop"), (Join-Path ([Environment]::GetFolderPath("Programs")) "Loki"))
New-Item -ItemType Directory -Force $dirs[1] | Out-Null
foreach ($d in $dirs) {
    foreach ($t in $targets) {
        $lnk = $shell.CreateShortcut((Join-Path $d "$($t.Name).lnk"))
        $lnk.TargetPath = $ps
        $lnk.Arguments = $t.Args
        $lnk.WorkingDirectory = $root
        $lnk.Save()
    }
}
Write-Host "Shortcuts added to your Desktop and Start menu (Loki folder)." -ForegroundColor Green
