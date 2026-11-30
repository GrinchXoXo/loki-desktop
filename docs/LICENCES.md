# Third-party licences (checked 24 Nov 2026)

| Component | Use | Licence | Where |
|---|---|---|---|
| obsproject/obs-plugintemplate @3e7d7ac | OBS plugin skeleton | GPL-2.0 | `obs/` only |
| locaal-ai/obs-localvocal @4905261 | reference: filter threading, installers | GPL-2.0 | reference only (plugin) |
| royshil/obs-cleanstream @c68c6ab | reference: audio-modifying filter | GPL-2.0 | reference only (plugin) |
| dieharders/example-tauri-python-server-sidecar @1cd93c9 | reference: Tauri + PyInstaller sidecar | Apache-2.0 | reference |
| numpy | engine | BSD-3 | engine |
| sounddevice / PortAudio | engine audio I/O | MIT | engine |
| websockets | engine worker client | BSD-3 | engine |
| PyAV (av) / FFmpeg libopus | engine Opus link | BSD-3 (PyAV); LGPL-2.1+ (FFmpeg wheels); BSD-3 (libopus) | engine, dynamic |
| keyring | engine token storage | MIT | engine |
| VB-CABLE | virtual mic | donationware; user installs; do NOT bundle without VB-Audio licence | — |

Rule: GPL code only inside `obs/`. The plugin talks to the closed engine over a localhost socket (`shared/protocol/obs-bridge.md`); no engine code is linked into the plugin.
Cloud mode ships no model. Local-mode items (X-VC, GLM-4-Voice tokenizer, ERes2Net, DFN3) see `claude/DESKTOP.md`.
