"""Add-a-voice for plugin users: prep contract, multipart upload, OBS list refresh."""

import asyncio
import io
import wave

import numpy as np
import pytest

from loki_engine import bridge as B
from loki_engine import voiceprep as vp
from loki_engine.api import LokiApi, Voice


def speech(seconds, rate=48_000, amp=0.3, lead_silence=1.0):
    t = np.arange(int(seconds * rate)) / rate
    x = (amp * np.sin(2 * np.pi * 180 * t) * (0.6 + 0.4 * np.sin(2 * np.pi * 3 * t))).astype(np.float32)
    pad = np.zeros(int(lead_silence * rate), np.float32)
    return np.concatenate([pad, x, pad])


def read_wav(b):
    with wave.open(io.BytesIO(b)) as w:
        return w.getnchannels(), w.getframerate(), w.getsampwidth(), w.getnframes() / w.getframerate()


def test_prepare_meets_server_contract():
    p = vp.prepare(np.stack([speech(50), speech(50)], axis=1), 48_000)
    ch, rate, width, secs = read_wav(p.wav)
    assert (ch, rate, width) == (1, 16_000, 2)
    assert 49 < secs <= 51 and p.trimmed_s > 1.5


def test_prepare_caps_at_60s_and_rejects_short_quiet_clipping():
    assert read_wav(vp.prepare(speech(75), 48_000).wav)[3] == pytest.approx(60, abs=0.01)
    with pytest.raises(vp.VoicePrepError, match="at least 45"):
        vp.prepare(speech(30), 48_000)
    with pytest.raises(vp.VoicePrepError, match="too quiet"):
        vp.prepare(speech(50, amp=0.02), 48_000)
    with pytest.raises(vp.VoicePrepError, match="silent"):
        vp.prepare(np.zeros(48_000 * 50, np.float32), 48_000)
    with pytest.raises(vp.VoicePrepError, match="clipping"):
        vp.prepare(np.clip(speech(50, amp=3.0), -1, 1), 48_000)


def test_load_file_reads_16bit_wav(tmp_path):
    f = tmp_path / "a.wav"
    with wave.open(str(f), "wb") as w:
        w.setnchannels(2), w.setsampwidth(2), w.setframerate(44_100)
        w.writeframes((np.stack([speech(2, 44_100)] * 2, axis=1) * 32767).astype("<i2").tobytes())
    x, rate = vp.load_file(f)
    assert rate == 44_100 and x.shape[1] == 2
    with pytest.raises(vp.VoicePrepError, match="not found"):
        vp.load_file(tmp_path / "missing.wav")


def test_create_voice_sends_multipart(monkeypatch):
    sent = {}

    class R:
        status, body = 201, {"id": "v_1", "name": "Me", "owner_type": "USER", "status": "READY"}

    def fake_request(method, url, *, raw=None, raw_type="", headers=None, timeout=30.0, **kw):
        sent.update(method=method, url=url, raw=raw, raw_type=raw_type)
        return R()

    api = LokiApi.__new__(LokiApi)
    api.cfg = type("C", (), {"api": "https://api.test/"})()
    api.auth = type("A", (), {"id_token": lambda self, force_refresh=False: "tok"})()
    api._device, api.client = "dev", "obs"
    monkeypatch.setattr("loki_engine.api.http.request", fake_request)
    v = api.create_voice("Me", b"RIFFxxxx", "RECORDED")
    assert v.id == "v_1" and sent["url"] == "https://api.test/v1/voices" and sent["method"] == "POST"
    assert sent["raw_type"].startswith("multipart/form-data; boundary=")
    body = sent["raw"]
    assert b'name="name"\r\n\r\nMe\r\n' in body and b'name="source_type"\r\n\r\nRECORDED' in body
    assert b'filename="voice.wav"' in body and b"RIFFxxxx" in body


def test_bridge_pushes_new_voice_list(monkeypatch):
    monkeypatch.setattr(B, "VOICES_REFRESH_S", 0.05)
    lists = [[Voice("a", "A")], [Voice("a", "A"), Voice("b", "B")]]
    calls = {"n": 0}

    def voices():
        calls["n"] += 1
        return lists[min(calls["n"] - 1, 1)]

    br = B.ObsBridge.__new__(B.ObsBridge)
    br.list_voices, br._voices_cache, br.voice_id = voices, [{"id": "a", "name": "A"}], "a"
    br._writer = object()
    frames, events = [], []
    br._send = frames.append
    br.emit = events.append

    async def go():
        stop = asyncio.Event()
        t = asyncio.create_task(br._voices_refresher(stop))
        await asyncio.sleep(0.25)
        stop.set()
        t.cancel()

    asyncio.run(go())
    assert len(frames) == 1  # unchanged lists are not resent
    assert [v["id"] for v in br._voices_cache] == ["a", "b"]
