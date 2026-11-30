# Loki Voice for OBS

An OBS audio filter that turns your mic into a Loki voice, live. Conversion runs in
Loki's cloud through the Loki engine on your PC; minutes come from your Loki account.

**Your real voice never goes out while the filter is on.** If the engine isn't
running, you're out of minutes, or anything goes wrong, the filter outputs silence.
Turn the filter off to use your normal mic.

## Use it

1. Start the engine: `.\tools\loki.ps1 obs` (sign in once first with `.\tools\loki.ps1 signin`).
2. OBS: **Settings → Audio → Sample rate = 48 kHz**.
3. Right-click your mic source → **Filters** → **+** → **Loki Voice**.
4. Pick a voice. Status shows *Live* when it's converting.
5. Conversion adds a short delay. If you're on camera, set your video source's
   **Advanced Audio Properties → Sync Offset** so lips match (start around 300 ms).

## Build (Windows)

**No local tools needed (recommended):** push the repo to GitHub. The `OBS plugin (Windows)`
workflow builds the DLL on GitHub's Windows machines; download the `loki-voice-obs-windows`
artifact from the run page (~1 MB) and run:

```powershell
powershell -ExecutionPolicy Bypass -File obs\tools\install.ps1 -FromZip "$HOME\Downloads\loki-voice-obs-windows.zip"
```

**Local build** (needs Visual Studio 2022 C++ Build Tools, CMake 3.28+, Git):

```powershell
powershell -ExecutionPolicy Bypass -File obs\tools\build.ps1
powershell -ExecutionPolicy Bypass -File obs\tools\install.ps1   # copies into OBS, run as admin if OBS is in Program Files
```

The first build downloads OBS 31.1.1 sources and dependencies (a few minutes).

## How it works

`src/plugin-main.c` registers the filter, downmixes to mono and swaps each block with
the engine through `src/loki-link.c` (a socket thread with lock-protected rings).
Protocol: `../shared/protocol/obs-bridge.md`.

Licence: GPL-2.0 (from obs-plugintemplate). See `README.template.md` for the original
template docs.
