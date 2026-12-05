"""Loki for OBS: the local bridge between the OBS plugin and Loki's cloud.

The OBS plugin (a GPL-2 audio filter, obs/) knows nothing about accounts,
billing or the worker. It connects to this engine on 127.0.0.1, sends the
filtered source's audio and plays back whatever comes back. Everything Loki
(sign-in, sessions, Opus link, playout) stays here, in the closed engine.

Mute rule (same as the phone app): the plugin outputs ONLY converted audio.
Before the session is live, while it wakes, reconnects, pauses, runs out of
minutes or when this engine isn't running, OBS gets silence. The user's real
voice is never heard. Switching the filter off in OBS is the only way back to
the raw mic.

Pacing: OBS's audio thread is the clock. For every AUDIO frame of N samples
the plugin sends, the engine immediately answers AUDIO_OUT with exactly N
samples pulled from the playout buffer (silence until primed). So OBS never
over- or under-runs, whatever the network does.

Wire format (little endian), see shared/protocol/obs-bridge.md:
    'L' 'K' | type u8 | flags u8 | length u32 | payload
    1 HELLO      plugin->engine  JSON {token, version, rate}
    2 AUDIO      plugin->engine  int16 mono @ rate
    3 STATUS     engine->plugin  JSON {state, text, voice_id, minutes_left}
    4 AUDIO_OUT  engine->plugin  int16 mono @ rate, same length as the AUDIO it answers
    5 VOICES     engine->plugin  JSON {voices: [{id, name}], selected}
    6 SET_VOICE  plugin->engine  JSON {voice_id}
"""
from __future__ import annotations

import asyncio
import threading
import json
import os
import secrets
import struct
import time
from pathlib import Path
from typing import Callable

import numpy as np

from .config import VERSION, loki_home
from .dsp import DEVICE_RATE, ENGINE_RATE, Decimator, Interpolator, JoinSmoother
from .playout import LIVE_PRIME_CHUNKS, LIVE_SLACK_CHUNKS, PlayoutBuffer

HDR = struct.Struct("<2sBBI")
MAGIC = b"LK"
HELLO, AUDIO, STATUS, AUDIO_OUT, VOICES, SET_VOICE = 1, 2, 3, 4, 5, 6
MAX_FRAME = 1 << 20
IDLE_PAUSE_S = 4.0  # no audio from OBS this long (filter off, source muted, OBS closed) -> end the session, stop billing
RESTART_DELAY_S = 3.0
VOICES_REFRESH_S = 30.0  # re-read the voice list so a voice added with `voice-add` shows up in OBS
FATAL_HINTS = ("out of Loki minutes", "sign in again", "isn't allowed")

ENGINE_CHUNK = 2560  # 160 ms @ 16 kHz, the worker's input frame


def engine_file() -> Path:
    return loki_home() / "engine.json"


def write_engine_file(port: int, token: str) -> Path:
    p = engine_file()
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps({"port": port, "token": token, "pid": os.getpid(), "version": VERSION}), encoding="utf-8")
    os.replace(tmp, p)
    return p


def frame(kind: int, payload: bytes = b"") -> bytes:
    return HDR.pack(MAGIC, kind, 0, len(payload)) + payload


def jframe(kind: int, obj: dict) -> bytes:
    return frame(kind, json.dumps(obj).encode())


async def read_frame(reader: asyncio.StreamReader) -> tuple[int, bytes]:
    head = await reader.readexactly(HDR.size)
    magic, kind, _flags, n = HDR.unpack(head)
    if magic != MAGIC or n > MAX_FRAME:
        raise ValueError("not a Loki bridge frame")
    return kind, await reader.readexactly(n) if n else b""


class BridgePipeline:
    """Pipeline (see session.Pipeline) whose mic is OBS and whose speaker is OBS."""

    def __init__(self, prime_chunks: int = LIVE_PRIME_CHUNKS, slack_chunks: int = LIVE_SLACK_CHUNKS):
        self.dec = Decimator()
        self.interp = Interpolator()
        self.joins = JoinSmoother()
        # Hard cap on queued audio: prime + slack + 2 chunks (700 ms on the default "low" setting).
        self.out_buf = PlayoutBuffer(prime_chunks=prime_chunks, slack_chunks=slack_chunks,
                                     max_lag_chunks=prime_chunks + slack_chunks + 2)
        self.queue: asyncio.Queue | None = None
        self.capturing = False
        self._frame = np.zeros(0, dtype=np.float32)
        self.in_level = 0.0

    # Called from the bridge for every AUDIO frame. Returns the AUDIO_OUT samples.
    def exchange(self, x: np.ndarray) -> np.ndarray:
        self.in_level = float(np.sqrt(np.mean(x * x))) if x.size else 0.0
        if self.capturing and self.queue is not None:
            self.queue.put_nowait(x)
        return self.out_buf.pull(x.size)

    def start_output(self):
        pass

    def start_capture(self, loop):
        self.queue = asyncio.Queue()
        self._frame = np.zeros(0, dtype=np.float32)
        self.capturing = True

    async def next_frame(self) -> np.ndarray:
        while self._frame.size < ENGINE_CHUNK:
            block = await self.queue.get()
            self._frame = np.concatenate([self._frame, self.dec.process(block)])
        f, self._frame = self._frame[:ENGINE_CHUNK], self._frame[ENGINE_CHUNK:]
        return f

    def deliver(self, pcm: np.ndarray, rate: int = ENGINE_RATE):
        if rate == ENGINE_RATE:
            pcm = self.joins.process(pcm)  # de-click worker window joins (OBS path only)
        y = self.interp.process(pcm) if rate == ENGINE_RATE else np.asarray(pcm, dtype=np.float32)
        self.out_buf.push(y)

    def stop(self):
        self.capturing = False
        self.joins.reset()
        self.out_buf.clear()  # muted again until the next session primes

    def snapshot(self) -> dict:
        st = self.out_buf.stats
        return {"mic_level": round(self.in_level, 4), "out_level": 0.0, "buffer_ms": self.out_buf.depth_ms(),
                "underruns": st.underruns, "trims": st.dropped_latency, "overflow_drops": st.dropped_overflow}


class ObsBridge:
    """TCP server for the plugin + the session lifecycle around it."""

    def __init__(self, make_session: Callable[[str, BridgePipeline, Callable], object], voices: Callable[[], list],
                 voice_id: str | None, on_event: Callable[[dict], None] = lambda e: None,
                 rate: int = DEVICE_RATE, host: str = "127.0.0.1", port: int = 0,
                 prime_chunks: int = LIVE_PRIME_CHUNKS, slack_chunks: int = LIVE_SLACK_CHUNKS):
        self.make_session = make_session
        self.list_voices = voices
        self.voice_id = voice_id
        self.emit = on_event
        self.rate = rate
        self.host, self.port = host, port
        self.token = secrets.token_hex(16)
        self.pipe = BridgePipeline(prime_chunks, slack_chunks)
        self.state = {"state": "off", "text": "Loki is off. Your mic is muted.", "voice_id": voice_id, "minutes_left": None}
        self._writer: asyncio.StreamWriter | None = None
        self._last_audio = 0.0
        self._session_task: asyncio.Task | None = None
        self._session_stop: asyncio.Event | None = None
        self._fatal = False
        self._voices_cache: list[dict] = []

    # ---- status ---------------------------------------------------------
    def set_state(self, state: str, text: str, **extra):
        self.state.update({"state": state, "text": text, **extra})
        self.emit({"type": "status", "text": f"[{state}] {text}"})
        self._send(jframe(STATUS, self.state))

    def _send(self, data: bytes):
        loop = getattr(self, "_loop", None)
        if loop is not None and threading.get_ident() != self._loop_thread:
            # Called from a worker thread (e.g. the "waking up" callback): hop onto the event loop.
            # Writing a transport off-thread trips an AssertionError in Windows' proactor loop.
            loop.call_soon_threadsafe(self._send, data)
            return
        w = self._writer
        if w is not None and not w.is_closing():
            try:
                w.write(data)
            except Exception:
                pass

    # ---- server ---------------------------------------------------------
    async def run(self, stop: asyncio.Event):
        self._loop, self._loop_thread = asyncio.get_running_loop(), threading.get_ident()
        server = await asyncio.start_server(self._client, self.host, self.port)
        self.port = server.sockets[0].getsockname()[1]
        path = write_engine_file(self.port, self.token)
        self.emit({"type": "status", "text": f"Loki for OBS is listening on {self.host}:{self.port} ({path})."})
        self.emit({"type": "status", "text": "In OBS: right-click your mic source > Filters > + > Loki Voice."})
        watch = asyncio.create_task(self._watchdog(stop))
        voices = asyncio.create_task(self._voices_refresher(stop))
        try:
            await stop.wait()
        finally:
            watch.cancel()
            voices.cancel()
            await self._stop_session()
            server.close()
            if self._writer is not None:
                self._writer.close()  # Python 3.12+: wait_closed waits for open connections
            try:
                await asyncio.wait_for(server.wait_closed(), 3)
            except asyncio.TimeoutError:
                pass
            try:
                data = json.loads(engine_file().read_text(encoding="utf-8"))
                if data.get("pid") == os.getpid():
                    engine_file().unlink()
            except Exception:
                pass

    async def _client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        try:
            kind, payload = await asyncio.wait_for(read_frame(reader), 5)
            hello = json.loads(payload or b"{}") if kind == HELLO else {}
            if kind != HELLO or not secrets.compare_digest(str(hello.get("token", "")), self.token):
                writer.close()
                return
            if self._writer is not None:  # newest plugin wins (e.g. OBS restarted)
                self._writer.close()
            self._writer = writer
            self.rate = int(hello.get("rate") or DEVICE_RATE)
            self.emit({"type": "status", "text": f"OBS plugin connected (v{hello.get('version', '?')}, {self.rate} Hz)."})
            self._send(jframe(STATUS, self.state))
            await self._send_voices()
            while True:
                kind, payload = await read_frame(reader)
                if kind == AUDIO:
                    x = np.frombuffer(payload, "<i2").astype(np.float32) / 32768.0
                    if self.rate != DEVICE_RATE:
                        y = np.zeros(x.size, np.float32)  # unsupported rate: stay muted
                        if self.state["state"] != "error":
                            self.set_state("error", f"OBS runs at {self.rate} Hz. Set Settings > Audio > Sample rate to 48 kHz.")
                    else:
                        self._last_audio = time.monotonic()
                        y = self.pipe.exchange(x)
                    self._send(frame(AUDIO_OUT, np.clip(np.round(y * 32767), -32768, 32767).astype("<i2").tobytes()))
                elif kind == SET_VOICE:
                    vid = json.loads(payload or b"{}").get("voice_id")
                    if vid and vid != self.voice_id:
                        self.voice_id, self._fatal = vid, False
                        self.state["voice_id"] = vid
                        await self._stop_session()
                        self.set_state("off", "Voice changed. Starting again...")
        except (asyncio.IncompleteReadError, ConnectionError, ValueError, asyncio.TimeoutError):
            pass
        finally:
            if self._writer is writer:
                self._writer = None
                self.emit({"type": "status", "text": "OBS plugin disconnected."})
            writer.close()

    async def _send_voices(self):
        try:
            if not self._voices_cache:
                self._voices_cache = [{"id": v.id, "name": v.name} for v in await asyncio.to_thread(self.list_voices)]
        except Exception as e:  # keep working with whatever voice was chosen on the command line
            self.emit({"type": "status", "text": f"Couldn't load your voices: {e}"})
        if self.voice_id is None and self._voices_cache:
            self.voice_id = self._voices_cache[0]["id"]
            self.state["voice_id"] = self.voice_id
        self._send(jframe(VOICES, {"voices": self._voices_cache, "selected": self.voice_id}))

    async def _voices_refresher(self, stop: asyncio.Event):
        """While OBS is connected, re-read the voice list now and then; resend it only if it changed."""
        while not stop.is_set():
            await asyncio.sleep(VOICES_REFRESH_S)
            if self._writer is None:
                continue
            try:
                fresh = [{"id": v.id, "name": v.name} for v in await asyncio.to_thread(self.list_voices)]
            except Exception:
                continue  # keep the old list; the next try may work
            if fresh and fresh != self._voices_cache:
                self._voices_cache = fresh
                self._send(jframe(VOICES, {"voices": fresh, "selected": self.voice_id}))
                self.emit({"type": "status", "text": f"Voice list updated ({len(fresh)} voices)."})

    # ---- lifecycle --------------------------------------------------------
    async def _watchdog(self, stop: asyncio.Event):
        """Start a session while OBS is sending audio; end it (stop billing) when OBS goes quiet."""
        while not stop.is_set():
            await asyncio.sleep(0.25)
            fresh = self._writer is not None and time.monotonic() - self._last_audio < IDLE_PAUSE_S
            running = self._session_task is not None and not self._session_task.done()
            if fresh and not running and not self._fatal and self.voice_id:
                self._start_session()
            elif not fresh and running:
                await self._stop_session()
                self.set_state("off", "Paused: OBS isn't sending audio. Not billing. Your mic is muted.")

    def _start_session(self):
        self._session_stop = asyncio.Event()
        session = self.make_session(self.voice_id, self.pipe, self._on_session_event)
        self.set_state("connecting", "Starting Loki... your mic stays muted until the converted voice is ready.")

        async def go():
            try:
                summary = await session.run(self._session_stop)
                reason = getattr(summary, "end_reason", "stopped")
                if any(h in reason for h in FATAL_HINTS):
                    self._fatal = True
                    self.set_state("error", reason + " Your mic is muted.")
                elif not self._session_stop.is_set():
                    self.set_state("off", f"Session ended ({reason}). Reconnecting... your mic is muted.")
                    await asyncio.sleep(RESTART_DELAY_S)
            except Exception as e:  # SessionError, ApiError, network...
                text = str(e) or type(e).__name__
                self._fatal = any(h in text for h in FATAL_HINTS)
                self.set_state("error", text + (" Your mic is muted." if self._fatal else " Retrying soon; your mic is muted."))
                if not self._fatal:
                    await asyncio.sleep(RESTART_DELAY_S * 3)
            finally:
                self.pipe.stop()

        self._session_task = asyncio.create_task(go())

    async def _stop_session(self):
        if self._session_stop is not None:
            self._session_stop.set()
        t = self._session_task
        if t is not None and not t.done():
            try:
                await asyncio.wait_for(asyncio.shield(t), 15)
            except Exception:
                t.cancel()
        self._session_task = None
        self.pipe.stop()

    def _on_session_event(self, e: dict):
        t = e.get("type")
        if t == "warming":
            self.set_state("waking", "Waking up Loki (1-3 min). Not billing yet. Your mic is muted.")
        elif t == "live":
            mins = None if e.get("unlimited") else (e.get("remaining_seconds") or 0) // 60
            self.set_state("live", "Live: OBS hears your Loki voice.", minutes_left=mins)
        elif t == "server_error":
            self.emit(e)
        elif t == "stats":
            self.emit(e)
