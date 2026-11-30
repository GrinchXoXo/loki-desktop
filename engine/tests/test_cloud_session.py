"""End-to-end CloudSession test against a fake worker speaking the real protocol."""

import asyncio
import base64
import json

import numpy as np
from conftest import Pacer
import pytest

from loki_engine.api import CompleteInfo, SessionGrant
from loki_engine.dsp import DEVICE_RATE
from loki_engine.session import CloudSession, Pipeline, ENGINE_CHUNK


class FakeDev:
    def __init__(self, i):
        self.index, self.name, self.hostapi, self.max_in, self.max_out = i, f"dev{i}", "test", 2, 2


class FakePipeline(Pipeline):
    """Real resamplers + playout; mic = 300 Hz tone fed in real time; output pulled in 10 ms blocks."""

    def __init__(self):
        super().__init__(FakeDev(1), FakeDev(2))
        self.played = []
        self._tasks = []

    def start_output(self):
        async def pull():
            pace = Pacer(0.01)
            while True:
                await pace.tick()
                self.played.append(self.out_buf.pull(480))
        self._tasks.append(asyncio.ensure_future(pull()))

    def start_capture(self, loop):
        self.queue = asyncio.Queue()
        t = np.arange(DEVICE_RATE * 30) / DEVICE_RATE
        sig = (0.3 * np.sin(2 * np.pi * 300 * t)).astype(np.float32)

        async def feed():
            i = 0
            pace = Pacer(0.01)
            while True:
                await pace.tick()
                self.queue.put_nowait(sig[i:i + 480])
                i += 480
        self._tasks.append(asyncio.ensure_future(feed()))

    def stop(self):
        for t in self._tasks:
            t.cancel()

    def snapshot(self):
        st = self.out_buf.stats
        return {"mic_level": 0, "out_level": 0, "buffer_ms": self.out_buf.depth_ms(),
                "underruns": st.underruns, "trims": st.dropped_latency, "overflow_drops": st.dropped_overflow}


class FakeApi:
    def __init__(self, url):
        self.url = url
        self.calls = []

    def bootstrap(self):
        self.calls.append("bootstrap")

    def start_session(self, voice_id, on_warming=None, should_cancel=None):
        self.calls.append("start")
        if on_warming:
            on_warming(5, 90)
        return SessionGrant("sess-1", "w1", self.url, "https://ref", "ticket-x", 600, False)

    def activate(self, sid):
        self.calls.append("activate")

    def complete(self, sid, attempts=4):
        self.calls.append("complete")
        return CompleteInfo(measured_duration_seconds=3)


async def fake_worker(ws, seen, close_code=None):
    pending = []
    async for raw in ws:
        m = json.loads(raw)
        t, p = m["type"], m["payload"]
        seen.append(t)
        if t == "session_start":
            assert p["session_id"] == "sess-1" and p["limit_ticket"] == "ticket-x"
            assert p["reference_audio_url"] == "https://ref" and p["sample_rate"] == 16000
            if close_code:
                await ws.close(close_code, "worker busy")
                return
            await ws.send(json.dumps({"type": "session_started", "payload": {"session_id": "sess-1", "status": "active"}}))
        elif t == "audio_chunk":
            assert len(base64.b64decode(p["pcm_data"])) == ENGINE_CHUNK * 2
            pending.append(p)
            if len(pending) == 3:
                pcm = b"".join(base64.b64decode(x["pcm_data"]) for x in pending)
                await asyncio.sleep(0.12)  # "inference"
                for x in pending[:2]:
                    await ws.send(json.dumps({"type": "chunk_dropped", "payload": {
                        "session_id": "sess-1", "sequence_number": x["sequence_number"], "reason": "engine_not_ready"}}))
                await ws.send(json.dumps({"type": "audio_chunk", "payload": {
                    "session_id": "sess-1", "sequence_number": pending[2]["sequence_number"],
                    "pcm_data": base64.b64encode(pcm).decode(), "total_latency_ms": 130}}))
                pending = []
        elif t == "session_end":
            await ws.send(json.dumps({"type": "session_ended", "payload": {"session_id": "sess-1"}}))


async def _run(seconds, close_code=None):
    import websockets

    seen = []
    server = await websockets.serve(lambda ws: fake_worker(ws, seen, close_code), "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    api = FakeApi(f"ws://127.0.0.1:{port}")
    pipe = FakePipeline()
    events = []
    sess = CloudSession(api, "voice-1", pipe, on_event=events.append)
    stop = asyncio.Event()
    asyncio.get_running_loop().call_later(seconds, stop.set)
    try:
        summary = await sess.run(stop)
    finally:
        server.close()
        await server.wait_closed()
    return summary, api, pipe, seen, events


def test_cloud_session_end_to_end():
    summary, api, pipe, seen, events = asyncio.run(_run(6.0))
    assert api.calls == ["bootstrap", "start", "activate", "complete"]
    assert seen[0] == "session_start" and seen[-1] == "session_end"
    assert summary.chunks_sent >= 30
    assert summary.chunks_back >= 9
    assert summary.throttled == 0 and summary.real_drops == 0
    assert summary.billed_seconds == 3 and summary.remaining_seconds == 597
    played = np.concatenate(pipe.played)
    nz = np.flatnonzero(np.abs(played) > 0.05)
    assert nz.size > 0
    # After priming, the converted tone plays continuously (no gaps).
    body = played[nz[0]: nz[0] + DEVICE_RATE * 3]
    win = body.reshape(-1, 480)
    assert np.min(np.sqrt(np.mean(win ** 2, axis=1))) > 0.1
    assert any(e.get("type") == "live" for e in events)


def test_cloud_session_worker_busy_message():
    from loki_engine.session import SessionError

    with pytest.raises(SessionError) as ei:
        asyncio.run(_run(5.0, close_code=4429))
    assert "busy" in str(ei.value)
