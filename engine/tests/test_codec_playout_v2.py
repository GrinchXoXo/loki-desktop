"""Opus link (both backends) and playout v2 rules (re-prime 2, fade-in, quiet-only governor)."""

import asyncio
import base64
import json

import numpy as np
import pytest

from loki_engine import codec
from loki_engine.dsp import float_to_pcm16
from loki_engine.playout import CHUNK_SAMPLES, PlayoutBuffer


def tone(seconds, rate, hz=300, amp=0.3):
    t = np.arange(int(seconds * rate)) / rate
    return (amp * np.sin(2 * np.pi * hz * t)).astype(np.float32)


@pytest.mark.parametrize("kind", ["libopus", "pyav"])
def test_opus_roundtrip(monkeypatch, kind):
    if kind == "pyav":
        monkeypatch.setattr(codec, "_load_lib", lambda: None)
    if codec.backend() != kind:
        pytest.skip(f"{kind} not installed here")
    enc, dec = codec.Encoder(), codec.Decoder()
    x = tone(1.0, 16000)
    wire = enc.encode(float_to_pcm16(x[:2560]))
    assert len(codec.unpack(wire)) == 8  # 160 ms = 8 x 20 ms packets
    out = [dec.decode(wire)]
    for i in range(2560, 16000, 2560):
        out.append(dec.decode(enc.encode(float_to_pcm16(x[i:i + 2560]))))
    y = np.concatenate(out)
    assert y.size == 16000 * dec.rate // 16000  # 1 s of audio at the decoder's rate
    assert 0.15 < float(np.sqrt(np.mean(y[dec.rate // 10:] ** 2))) < 0.3  # tone survives


def test_silence_until_primed_then_reprime_two_and_fade():
    b = PlayoutBuffer(prime_chunks=5)
    loud = np.full(CHUNK_SAMPLES, 0.5, np.float32)
    for _ in range(4):
        b.push(loud)
    assert not np.any(b.pull(CHUNK_SAMPLES))  # 4 < prime 5: muted
    b.push(loud)
    assert np.all(b.pull(CHUNK_SAMPLES) == 0.5)  # primed
    while b.stats.depth_chunks or b._q:
        b.pull(CHUNK_SAMPLES)
    assert not np.any(b.pull(CHUNK_SAMPLES)) and b.stats.underruns == 1
    b.push(loud)
    assert not np.any(b.pull(CHUNK_SAMPLES))  # 1 < re-prime 2
    b.push(loud)
    first = b.pull(CHUNK_SAMPLES)
    assert first[0] < 0.01 and first[479] > 0.49 and first[-1] == 0.5  # 10 ms fade-in, no click


def test_governor_drops_only_quiet_chunks():
    b = PlayoutBuffer(prime_chunks=1, slack_chunks=2, window_ticks=3)
    loud = np.full(CHUNK_SAMPLES, 0.5, np.float32)
    for _ in range(12):
        b.push(loud)
    for _ in range(6):
        b.pull(CHUNK_SAMPLES)
    assert b.stats.dropped_latency == 0  # speech is never cut
    b.push(np.zeros(CHUNK_SAMPLES, np.float32))  # a pause at the tail
    for _ in range(3):
        b.pull(CHUNK_SAMPLES)
    q = PlayoutBuffer(prime_chunks=1, slack_chunks=2, window_ticks=3)
    for i in range(10):
        q.push(np.zeros(CHUNK_SAMPLES, np.float32) if i % 2 else loud)
    for _ in range(3):
        q.pull(CHUNK_SAMPLES)
    assert q.stats.dropped_latency == 1  # a pause near the head goes


def test_cloud_session_uses_opus_when_worker_acks(monkeypatch):
    if codec.backend() is None:
        pytest.skip("no opus here")
    import websockets
    from test_cloud_session import FakeApi, FakePipeline
    from loki_engine.session import CloudSession

    seen = {"opus_in": 0}

    async def worker(ws):
        dec, enc, pending = codec.Decoder(), codec.Encoder(), []
        async for raw in ws:
            m = json.loads(raw)
            t, p = m["type"], m["payload"]
            if t == "session_start":
                assert p["audio_encodings"] == ["opus"] and p["audio_bitrate"] == 32000
                await ws.send(json.dumps({"type": "session_started", "payload": {"session_id": "sess-1", "audio_encoding": "opus"}}))
            elif t == "audio_chunk":
                assert p["encoding"] == "opus"
                seen["opus_in"] += 1
                pending.append(p)
                if len(pending) == 3:
                    x = np.concatenate([dec.decode(base64.b64decode(c["pcm_data"])) for c in pending])
                    if dec.rate != 16000:
                        x = x[::3]
                    out = enc.encode(float_to_pcm16(x))
                    await ws.send(json.dumps({"type": "audio_chunk", "payload": {
                        "session_id": "sess-1", "encoding": "opus", "pcm_data": base64.b64encode(out).decode()}}))
                    pending = []
            elif t == "session_end":
                await ws.send(json.dumps({"type": "session_ended", "payload": {}}))

    async def go():
        server = await websockets.serve(worker, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        pipe = FakePipeline()
        stop = asyncio.Event()
        asyncio.get_running_loop().call_later(5, stop.set)
        try:
            s = await CloudSession(FakeApi(f"ws://127.0.0.1:{port}"), "v", pipe).run(stop)
        finally:
            server.close()
            await server.wait_closed()
        return s, pipe

    summary, pipe = asyncio.run(go())
    assert seen["opus_in"] >= 20 and summary.chunks_back >= 6
    played = np.concatenate(pipe.played)
    assert float(np.max(np.abs(played))) > 0.15  # converted tone came back through Opus
