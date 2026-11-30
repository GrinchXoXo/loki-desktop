# OBS bridge protocol (loki-bridge/1)

The OBS plugin (GPL, `obs/`) and the Loki engine (closed, `engine/`) talk over a
localhost TCP socket. The plugin never touches the network, accounts or billing.

## Discovery

The engine writes `engine.json` when it starts listening:

| OS | Path |
|---|---|
| Windows | `%LOCALAPPDATA%\Loki\engine.json` |
| Linux | `~/.local/share/loki/engine.json` |

```json
{"port": 51234, "token": "<random>", "pid": 4242, "version": "0.1.0"}
```

The engine binds `127.0.0.1` only. The token is fresh on every start, so a stale
file just fails the handshake and the plugin retries.

## Framing

Every frame: 8-byte header, then payload.

| Bytes | Field |
|---|---|
| 0–1 | magic `'L' 'K'` |
| 2 | type (u8) |
| 3 | flags (u8, 0) |
| 4–7 | payload length (u32 LE, max 1 MiB) |

| Type | Name | Direction | Payload |
|---|---|---|---|
| 1 | HELLO | plugin → engine | JSON `{"token","rate","version"}` |
| 2 | AUDIO | plugin → engine | mono PCM s16le at `rate` |
| 3 | STATUS | engine → plugin | JSON `{"state","text",...}` |
| 4 | AUDIO_OUT | engine → plugin | mono PCM s16le, same length as the AUDIO it answers |
| 5 | VOICES | engine → plugin | JSON `{"voices":[{"id","name"}],"selected":id}` |
| 6 | SET_VOICE | plugin → engine | JSON `{"voice_id"}` |

## Timing

OBS's audio clock drives everything. The plugin sends one AUDIO frame per filter
block; the engine answers each with exactly one AUDIO_OUT pulled from its playout
buffer (silence while it primes or underruns). No clocks to reconcile.

Only 48 kHz is supported. At any other rate the engine returns silence and sets
STATUS `error` telling the user to change OBS's sample rate.

## Sessions and billing

- A cloud session starts when AUDIO starts flowing.
- After `IDLE_PAUSE_S` (4 s) with no AUDIO — filter off, source muted, OBS closed —
  the engine completes the session, so billing stops.
- Fatal hints (out of minutes, sign in again) stop retries until the user acts.
- Every API call carries `X-Loki-Client: obs`, so the admin console splits OBS revenue.

## Mute rule

The raw mic never reaches the stream while the filter is on. The plugin outputs
converted audio or silence — never passthrough — when the engine is missing,
connecting, priming, erroring or out of minutes. Only turning the filter off
restores the raw mic.
