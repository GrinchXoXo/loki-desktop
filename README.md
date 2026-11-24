# Loki Desktop (Windows) + Loki OBS plugin

| Folder | What |
|---|---|
| `engine/` | Python sidecar: audio I/O (WASAPI), 48k<->16k resampling, paced playout + latency governor, cloud client (Firebase sign-in, Loki API, worker WebSocket). CLI `loki-engine`. |
| `app/` | Tauri UI (step 3) |
| `obs/` | OBS audio filter "Loki Voice" (step 4, GPL-2) |
| `shared/protocol/` | Wire protocol notes |
| `tools/` | PowerShell setup/build scripts |
| `_refs/` | read-only reference clones (gitignored) |

## Cloud mode quick start
```powershell
cd "C:\Users\HomePC\Desktop\Voice Cloning\loki-desktop"
powershell -ExecutionPolicy Bypass -File tools\setup-engine.ps1   # venv, tests, device list
.\tools\loki.ps1 signin                       # email + hidden password
.\tools\loki.ps1 voices
.\tools\loki.ps1 loopback                     # no cloud: mic -> VB-CABLE, delayed
.\tools\loki.ps1 run --voice "<name>"          # live: mic -> Loki voice -> VB-CABLE
```
In Discord/WhatsApp/Zoom/OBS pick **CABLE Output (VB-Audio Virtual Cable)** as the microphone.
Needs VB-CABLE (https://vb-audio.com/Cable/, admin install + reboot).
