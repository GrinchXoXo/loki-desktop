# OBS test checklist

Run `.\tools\loki.ps1 obs --voice "<name>"` in one window, OBS in another.

| # | Do | Expect |
|---|---|---|
| 1 | OBS Settings → Audio → 48 kHz, restart OBS | — |
| 2 | Add **Loki Voice** filter to mic, engine NOT running | Status: "Loki for OBS isn't running…". Mic meter silent. |
| 3 | Start engine | Within ~5 s: Connected → Live. Converted voice on the meter / monitor. |
| 4 | Speak 2 minutes | No crackle, no robot stutter, no real voice leaking. |
| 5 | Change voice in the combo | Short silence, then the new voice. |
| 6 | Stop the engine mid-speech | Silence at once (no raw mic). Status says not running. |
| 7 | Start it again | Back to Live without touching OBS. |
| 8 | Disable the filter | Raw mic returns. After ~4 s engine log shows session complete. |
| 9 | Set OBS to 44.1 kHz | Silence + status asks for 48 kHz. |
| 10 | Record 30 s on camera, tune Sync Offset | Lips match. Note the offset you used. |
| 11 | Admin console → Users → you | Session tagged **OBS plugin**, minutes deducted. |

Report back: which steps failed, the engine window's last 20 lines, and OBS log
(Help → Log Files → Upload Current Log File).
