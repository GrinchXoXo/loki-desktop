"""Live conversion sessions: cloud (Oracle API + AWS worker) and a local loopback test.

Audio path (both modes):
  mic 48k -> Decimator -> 160 ms PCM16 16k frames -> [worker | loopback]
  -> 16k PCM16 -> Interpolator -> PlayoutBuffer (paced by the output device) -> VB-CABLE
                                    \\-> optional monitor PlayoutBuffer -> headphones

Worker protocol (worker/server.py, VoiceConversionWebSocket.kt), all JSON text frames
{"type": ..., "payload": {...}}:
  -> session_start {session_id, voice_id, reference_audio_path, reference_audio_url?,
                    sample_rate:16000, config, limit_ticket}
  <- session_started {session_id, status}
  -> audio_chunk {session_id, sequence_number, timestamp_us, sample_rate, channels, pcm_data(b64)}
  <- audio_chunk {..., pcm_data, inference_latency_ms, total_latency_ms}   (480 ms bursts)
  <- chunk_dropped {session_id, sequence_number, reason}  (engine_not_ready = merged, NOT loss)
  <- metrics {...}  <- limit_reached {}  <- error {message}
  -> session_end {session_id, flush}   <- session_ended {session_id}
Close codes: 4401 ticket, 4402 minutes, 4409 dup, 4429 busy, 4408 idle, 4407 inference timeout.
"""

from __future__ import annotations

import asyncio
import base64
import json
import time
from dataclasses import dataclass, field
from typing import Callable

import numpy as np

from . import codec
from .api import ApiError, LokiApi, SessionGrant
from .audio_io import Capture, Device, Playback
from .dsp import ENGINE_RATE, Decimator, Interpolator, float_to_pcm16, pcm16_to_float
from .playout import LIVE_SLACK_CHUNKS, LIVE_PRIME_CHUNKS, PlayoutBuffer

ENGINE_CHUNK = 2560  # 160 ms @ 16 kHz
STALL_OUTSTANDING_SAMPLES = 4 * ENGINE_RATE  # >= 4 s in flight ...
STALL_SILENCE_S = 4.0  # ... AND nothing back for 4 s -> only then skip capture
SESSION_STARTED_TIMEOUT_S = 60.0

CLOSE_TEXT = {
    4401: "The server rejected the session ticket (it may have expired). Press Start again.",
    4402: "You're out of Loki minutes. Top up in the Loki app or website.",
    4409: "This session is already connected from somewhere else.",
    4429: "All Loki servers are busy (one live session per server right now). Try again in a minute.",
    4408: "The server closed the session because no audio arrived for too long (check your mic).",
    4407: "The server took too long converting audio and closed the session. Press Start again.",
}

EventSink = Callable[[dict], None]


class SessionError(RuntimeError):
    pass


@dataclass
class Summary:
    mode: str
    seconds: float = 0.0
    chunks_sent: int = 0
    chunks_back: int = 0
    throttled: int = 0
    underruns: int = 0
    trims: int = 0
    overflow_drops: int = 0
    real_drops: int = 0
    billed_seconds: int | None = None
    remaining_seconds: int | None = None
    unlimited: bool = False
    end_reason: str = "stopped"
    extra: dict = field(default_factory=dict)

    def text(self) -> str:
        lines = [f"Session ended ({self.end_reason}) after {self.seconds:.0f} s."]
        if self.billed_seconds is not None:
            lines.append(f"Time used: {self.billed_seconds // 60} min {self.billed_seconds % 60} s.")
        if self.unlimited:
            lines.append("Minutes left: Unlimited.")
        elif self.remaining_seconds is not None:
            r = max(0, self.remaining_seconds)
            lines.append(f"Minutes left: about {r // 60} min {r % 60} s.")
        lines.append(f"Audio: {self.chunks_sent} sent, {self.chunks_back} converted bursts, "
                     f"{self.underruns} gaps, {self.trims} latency trims"
                     + (f", {self.throttled} skipped (server stalled)" if self.throttled else "")
                     + (f", {self.real_drops} dropped by server" if self.real_drops else "") + ".")
        return "\n".join(lines)


class Pipeline:
    def __init__(self, in_dev: Device, out_dev: Device, monitor_dev: Device | None = None,
                 prime_chunks: int = LIVE_PRIME_CHUNKS, monitor_gain: float = 1.0):
        self.dec = Decimator()
        self.interp = Interpolator()
        self.out_buf = PlayoutBuffer(prime_chunks=prime_chunks, max_lag_chunks=prime_chunks + LIVE_SLACK_CHUNKS + 2)
        self.mon_buf = PlayoutBuffer(prime_chunks=prime_chunks) if monitor_dev else None
        self.in_dev = in_dev
        self.playback = Playback(out_dev, self.out_buf)
        self.monitor = Playback(monitor_dev, self.mon_buf, gain=monitor_gain) if monitor_dev else None
        self.capture: Capture | None = None
        self.queue: asyncio.Queue | None = None
        self._frame = np.zeros(0, dtype=np.float32)

    def start_output(self):
        self.playback.start()
        if self.monitor:
            self.monitor.start()

    def start_capture(self, loop):
        self.queue = asyncio.Queue()
        self.capture = Capture(self.in_dev, loop, self.queue)
        self.capture.start()

    async def next_frame(self) -> np.ndarray:
        """Next 160 ms engine frame (float32, 16 kHz). Carries partial frames."""
        while self._frame.size < ENGINE_CHUNK:
            block = await self.queue.get()
            self._frame = np.concatenate([self._frame, self.dec.process(block)])
        f, self._frame = self._frame[:ENGINE_CHUNK], self._frame[ENGINE_CHUNK:]
        return f

    def deliver(self, pcm: np.ndarray, rate: int = ENGINE_RATE):
        """Converted audio from the worker: 16 kHz (PCM / libopus) or already 48 kHz (PyAV Opus)."""
        y = self.interp.process(pcm) if rate == ENGINE_RATE else np.asarray(pcm, dtype=np.float32)
        self.out_buf.push(y)
        if self.mon_buf is not None:
            self.mon_buf.push(y)

    def stop(self):
        for s in (self.capture, self.playback, self.monitor):
            if s is not None:
                try:
                    s.stop()
                except Exception:
                    pass

    def snapshot(self) -> dict:
        st = self.out_buf.stats
        return {
            "mic_level": round(self.capture.level, 4) if self.capture else 0.0,
            "out_level": round(self.playback.level, 4),
            "buffer_ms": self.out_buf.depth_ms(),
            "underruns": st.underruns,
            "trims": st.dropped_latency,
            "overflow_drops": st.dropped_overflow,
        }


def _close_info(ws, exc=None) -> tuple[int | None, str]:
    code = getattr(ws, "close_code", None)
    reason = getattr(ws, "close_reason", "") or ""
    rcvd = getattr(exc, "rcvd", None) if exc is not None else None
    if rcvd is not None:
        code, reason = rcvd.code, rcvd.reason
    return code, reason


class CloudSession:
    def __init__(self, api: LokiApi, voice_id: str, pipeline: Pipeline, on_event: EventSink = lambda e: None):
        self.api = api
        self.voice_id = voice_id
        self.p = pipeline
        self.emit = on_event
        self.grant: SessionGrant | None = None
        self.summary = Summary(mode="cloud")
        self._sent_samples = 0
        self._accounted_samples = 0
        self._last_rx = 0.0
        self._last_server_latency_ms = 0.0
        self._metrics: dict = {}
        self._enc: codec.Encoder | None = None
        self._dec: codec.Decoder | None = None

    async def run(self, stop: asyncio.Event) -> Summary:
        import websockets

        loop = asyncio.get_running_loop()
        self.emit({"type": "status", "text": "Checking your Loki account..."})
        await asyncio.to_thread(self.api.bootstrap)

        def on_warming(retry, eta):
            self.emit({"type": "warming", "retry_after": retry, "eta": eta,
                       "text": f"Waking up Loki (first start can take ~90 s){f', ~{eta} s' if eta else ''}..."})

        self.emit({"type": "status", "text": "Starting session..."})
        self.grant = await asyncio.to_thread(self.api.start_session, self.voice_id, on_warming, stop.is_set)
        g = self.grant
        self.summary.unlimited = g.unlimited
        activated = False
        t_active = 0.0
        try:
            self.p.start_output()
            self.emit({"type": "status", "text": "Connecting to the voice server..."})
            try:
                ws = await websockets.connect(g.ws_url, max_size=None, ping_interval=20, ping_timeout=20,
                                              open_timeout=30, close_timeout=5)
            except Exception as e:
                raise SessionError(f"Couldn't connect to the voice server: {e}") from e
            started = asyncio.Event()
            ended = asyncio.Event()
            async with ws:
                await ws.send(json.dumps({"type": "session_start", "payload": {
                    "session_id": g.session_id, "voice_id": self.voice_id, "reference_audio_path": "",
                    **({"reference_audio_url": g.reference_audio_url} if g.reference_audio_url else {}),
                    "sample_rate": ENGINE_RATE, "config": {"device": "cpu", "model": "120ms"},
                    # Same audio link as the phone app: Opus 32 kbit/s, else PCM16.
                    **({"audio_encodings": [codec.ENCODING], "audio_encoding": codec.ENCODING,
                        "audio_bitrate": codec.CALL_BITRATE} if codec.backend() else {}),
                    **({"limit_ticket": g.limit_ticket} if g.limit_ticket else {}),
                }}))
                rx = asyncio.create_task(self._receiver(ws, started, ended, stop))
                try:
                    await asyncio.wait_for(_first(started.wait(), rx, stop.wait()), SESSION_STARTED_TIMEOUT_S)
                except asyncio.TimeoutError:
                    raise SessionError("The voice server didn't answer in 60 s. Press Start again.")
                if not started.is_set():
                    code, reason = _close_info(ws)
                    if stop.is_set() and code is None:
                        self.summary.end_reason = "cancelled"
                        return self.summary
                    raise SessionError(CLOSE_TEXT.get(code, f"The voice server closed the connection ({code} {reason})."))
                try:
                    await asyncio.to_thread(self.api.activate, g.session_id)
                except ApiError as e:
                    raise SessionError(f"Couldn't start billing for this session: {e}") from e
                activated = True
                t_active = time.monotonic()
                self._last_rx = time.monotonic()
                self.p.start_capture(loop)
                self.emit({"type": "live", "text": "Live. Speak now.", "session_id": g.session_id,
                           "remaining_seconds": g.remaining_seconds, "unlimited": g.unlimited})
                tx = asyncio.create_task(self._sender(ws, g.session_id, stop))
                st = asyncio.create_task(self._stats(stop, t_active))
                await stop.wait()
                tx.cancel()
                st.cancel()
                if not ws_closed(ws):
                    try:
                        await ws.send(json.dumps({"type": "session_end",
                                                  "payload": {"session_id": g.session_id, "flush": True}}))
                        await asyncio.wait_for(ended.wait(), 3)
                    except Exception:
                        pass
                rx.cancel()
            code, reason = _close_info(ws)
            if self.summary.end_reason == "stopped" and code not in (None, 1000, 1001) and code in CLOSE_TEXT:
                self.summary.end_reason = CLOSE_TEXT[code]
        finally:
            self.p.stop()
            if t_active:
                self.summary.seconds = time.monotonic() - t_active
            if g is not None:
                info = await asyncio.to_thread(self.api.complete, g.session_id)
                if info is not None and activated:
                    self.summary.billed_seconds = info.measured_duration_seconds
                    if not g.unlimited and g.remaining_seconds:
                        self.summary.remaining_seconds = g.remaining_seconds - info.measured_duration_seconds
            snap = self.p.snapshot()
            self.summary.underruns = snap["underruns"]
            self.summary.trims = snap["trims"]
            self.summary.overflow_drops = snap["overflow_drops"]
        return self.summary

    async def _receiver(self, ws, started, ended, stop):
        import websockets

        try:
            async for raw in ws:
                if isinstance(raw, bytes):
                    continue
                msg = json.loads(raw)
                t = msg.get("type")
                p = msg.get("payload") or {}
                if t == "session_started":
                    if p.get("audio_encoding") == codec.ENCODING and codec.backend():
                        self._enc, self._dec = codec.Encoder(codec.CALL_BITRATE), codec.Decoder()
                    self.emit({"type": "status", "text": f"Audio link: {'Opus' if self._enc else 'PCM'}"})
                    started.set()
                elif t == "audio_chunk":
                    raw_b = base64.b64decode(p.get("pcm_data", ""))
                    if p.get("encoding") == codec.ENCODING and self._dec is not None:
                        x, rate = self._dec.decode(raw_b), self._dec.rate
                    else:
                        x, rate = pcm16_to_float(raw_b), ENGINE_RATE
                    self.p.deliver(x, rate)
                    self._accounted_samples += x.size * ENGINE_RATE // rate
                    self._last_rx = time.monotonic()
                    self._last_server_latency_ms = float(p.get("total_latency_ms") or 0)
                    self.summary.chunks_back += 1
                elif t == "chunk_dropped":
                    self._accounted_samples += ENGINE_CHUNK
                    self._last_rx = time.monotonic()
                    if p.get("reason") != "engine_not_ready":
                        self.summary.real_drops += 1
                elif t == "metrics":
                    self._metrics = p
                elif t == "limit_reached":
                    self.summary.end_reason = CLOSE_TEXT[4402]
                    stop.set()
                elif t == "session_ended":
                    ended.set()
                elif t == "error":
                    self.emit({"type": "server_error", "text": str(p.get("message", ""))[:200]})
        except websockets.ConnectionClosed as e:
            code, reason = _close_info(ws, e)
            if code in CLOSE_TEXT and self.summary.end_reason == "stopped":
                self.summary.end_reason = CLOSE_TEXT[code]
        finally:
            if not stop.is_set() and started.is_set():
                if self.summary.end_reason == "stopped":
                    code, reason = _close_info(ws)
                    self.summary.end_reason = CLOSE_TEXT.get(code, f"connection lost ({code} {reason})".strip())
                stop.set()

    async def _sender(self, ws, session_id, stop):
        t0 = time.monotonic()
        seq = 0
        while not stop.is_set():
            frame = await self.p.next_frame()
            now = time.monotonic()
            outstanding = self._sent_samples - self._accounted_samples
            if outstanding >= STALL_OUTSTANDING_SAMPLES and now - self._last_rx >= STALL_SILENCE_S:
                self.summary.throttled += 1
                continue
            pcm = float_to_pcm16(frame)
            payload = {"session_id": session_id, "sequence_number": seq,
                       "timestamp_us": int((now - t0) * 1e6), "sample_rate": ENGINE_RATE, "channels": 1}
            if self._enc is not None:
                payload["encoding"] = codec.ENCODING
                payload["pcm_data"] = base64.b64encode(self._enc.encode(pcm)).decode()
            else:
                payload["pcm_data"] = base64.b64encode(pcm).decode()
            try:
                await ws.send(json.dumps({"type": "audio_chunk", "payload": payload}))
            except Exception:
                return
            seq += 1
            self._sent_samples += ENGINE_CHUNK
            self.summary.chunks_sent += 1

    async def _stats(self, stop, t_active):
        while not stop.is_set():
            await asyncio.sleep(2)
            snap = self.p.snapshot()
            snap.update({
                "type": "stats",
                "elapsed_s": int(time.monotonic() - t_active),
                "sent": self.summary.chunks_sent,
                "back": self.summary.chunks_back,
                "in_flight_ms": max(0, self._sent_samples - self._accounted_samples) * 1000 // ENGINE_RATE,
                "server_ms": round(self._last_server_latency_ms),
                "throttled": self.summary.throttled,
                "rtf": self._metrics.get("rtf"),
            })
            self.emit(snap)


class LoopbackSession:
    """No cloud: mic -> 16k -> (simulated 480 ms worker bursts) -> 48k -> output.

    Tests the device path, resamplers and playout before spending minutes.
    """

    def __init__(self, pipeline: Pipeline, burst_ms: int = 480, delay_ms: int = 300,
                 on_event: EventSink = lambda e: None):
        self.p = pipeline
        self.burst = max(1, burst_ms // 160)
        self.delay = delay_ms / 1000
        self.emit = on_event
        self.summary = Summary(mode="loopback")

    async def run(self, stop: asyncio.Event) -> Summary:
        loop = asyncio.get_running_loop()
        self.p.start_output()
        self.p.start_capture(loop)
        t0 = time.monotonic()
        self.emit({"type": "live", "text": "Loopback live: you should hear yourself on the output, slightly delayed."})

        async def stats():
            while not stop.is_set():
                await asyncio.sleep(2)
                s = self.p.snapshot()
                s.update({"type": "stats", "elapsed_s": int(time.monotonic() - t0), "sent": self.summary.chunks_sent})
                self.emit(s)

        async def pump():
            group = []
            while not stop.is_set():
                group.append(await self.p.next_frame())
                self.summary.chunks_sent += 1
                if len(group) >= self.burst:
                    data = np.concatenate(group)
                    group = []
                    loop.call_later(self.delay, self.p.deliver, data)

        tasks = [asyncio.create_task(pump()), asyncio.create_task(stats())]
        try:
            await stop.wait()
        finally:
            for t in tasks:
                t.cancel()
            self.p.stop()
            snap = self.p.snapshot()
            self.summary.seconds = time.monotonic() - t0
            self.summary.underruns = snap["underruns"]
            self.summary.trims = snap["trims"]
        return self.summary


def ws_closed(ws) -> bool:
    state = getattr(ws, "state", None)
    if state is not None:
        return getattr(state, "name", str(state)) in ("CLOSING", "CLOSED")
    return bool(getattr(ws, "closed", False))


async def _first(*aws):
    tasks = [asyncio.ensure_future(a) for a in aws]
    done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    for t in pending:
        if not (t is tasks[1]):  # never cancel the receiver task passed in
            t.cancel()
    return done
