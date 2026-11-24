# Worker WebSocket protocol (as used by Android and Loki Desktop)

Source of truth: `voice-conversion/worker/server.py`; client ports: `android-client/.../VoiceConversionWebSocket.kt`,
`engine/loki_engine/session.py` (module docstring lists every message and close code).

Cloud flow: `POST /v1/me` -> `POST /v1/commercial/sessions/start` (202 warming loop <= 300 s, 503 = wake failed)
-> WS `ws_url` -> `session_start` (session_id = commercial session id, limit_ticket, reference_audio_url)
-> wait `session_started` -> `POST .../activate` -> stream 160 ms PCM16 16 kHz mono chunks
-> `session_end{flush}` -> `session_ended` -> `POST .../complete` (bounded retries).
