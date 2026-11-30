"""Loki for OBS bridge: token check, OBS-clocked exchange, mute until live, pause stops billing."""

import asyncio
import json

import numpy as np
from conftest import Pacer
import pytest

from loki_engine import bridge as B
from loki_engine.api import Voice
from loki_engine.session import CloudSession
from test_cloud_session import FakeApi, fake_worker


class Plugin:
    """Minimal stand-in for the C plugin: 10 ms frames at 48 kHz, paced in real time."""

    def __init__(self, port, token):
        self.port, self.token = port, token
        self.out, self.status, self.voices = [], [], None

    async def connect(self):
        self.r, self.w = await asyncio.open_connection("127.0.0.1", self.port)
        self.w.write(B.jframe(B.HELLO, {"token": self.token, "version": "test", "rate": 48000}))
        self.reader = asyncio.create_task(self._read())

    async def _read(self):
        try:
            while True:
                kind, p = await B.read_frame(self.r)
                if kind == B.AUDIO_OUT:
                    self.out.append(np.frombuffer(p, "<i2").astype(np.float32) / 32768)
                elif kind == B.STATUS:
                    self.status.append(json.loads(p)["state"])
                elif kind == B.VOICES:
                    self.voices = json.loads(p)
        except (asyncio.IncompleteReadError, ConnectionError):
            pass

    async def stream(self, seconds, amp=0.3):
        t = np.arange(480) / 48000
        pace = Pacer(0.01)
        for i in range(int(seconds * 100)):
            x = amp * np.sin(2 * np.pi * 300 * (t + i * 0.01))
            self.w.write(B.frame(B.AUDIO, (x * 32767).astype("<i2").tobytes()))
            await self.w.drain()
            await pace.tick()


async def scenario(tmp_path, monkeypatch, bad_token=False):
    import websockets

    monkeypatch.setenv("LOKI_HOME", str(tmp_path))
    monkeypatch.setattr(B, "IDLE_PAUSE_S", 1.0)
    seen = []
    server = await websockets.serve(lambda ws: fake_worker(ws, seen), "127.0.0.1", 0)
    api = FakeApi(f"ws://127.0.0.1:{server.sockets[0].getsockname()[1]}")
    bridge = B.ObsBridge(lambda vid, pipe, ev: CloudSession(api, vid, pipe, on_event=ev),
                         lambda: [Voice("voice-1", "Amara"), Voice("voice-2", "Tobi")], None)
    stop = asyncio.Event()
    task = asyncio.create_task(bridge.run(stop))
    await asyncio.sleep(0.2)
    info = json.loads((tmp_path / "engine.json").read_text())
    plugin = Plugin(info["port"], "wrong" if bad_token else info["token"])
    await plugin.connect()
    if bad_token:
        await asyncio.sleep(0.3)
        stop.set(); await task; server.close()
        return plugin, api, bridge
    await plugin.stream(5.0)
    calls_live = list(api.calls)
    await asyncio.sleep(2.0)  # OBS goes quiet (filter off) -> pause, stop billing
    stop.set()
    await task
    server.close()
    await server.wait_closed()
    return plugin, api, bridge, calls_live


def test_bridge_mutes_until_live_then_converts_then_pauses(tmp_path, monkeypatch):
    plugin, api, bridge, calls_live = asyncio.run(scenario(tmp_path, monkeypatch))
    assert plugin.voices["selected"] == "voice-1" and len(plugin.voices["voices"]) == 2
    out = np.concatenate(plugin.out)
    assert out.size >= 48000 * 4  # one AUDIO_OUT per AUDIO, same length (OBS clock)
    loud = np.flatnonzero(np.abs(out) > 0.05)
    assert loud.size, "converted audio never arrived"
    assert loud[0] > 48000 * 0.5  # first ~0.5 s+ was silence: real voice never passed through
    assert "connecting" in plugin.status and "live" in plugin.status
    assert calls_live[:3] == ["bootstrap", "start", "activate"]
    assert api.calls[-1] == "complete"  # paused when OBS went quiet: billing stopped
    assert plugin.status[-1] == "off"


def test_bridge_rejects_wrong_token(tmp_path, monkeypatch):
    plugin, api, bridge = asyncio.run(scenario(tmp_path, monkeypatch, bad_token=True))
    assert plugin.out == [] and api.calls == []
