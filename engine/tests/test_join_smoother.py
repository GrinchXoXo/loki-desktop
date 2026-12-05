"""De-click at worker window joins and governor splices (OBS pops)."""

import numpy as np

from loki_engine.dsp import JoinSmoother
from loki_engine.playout import PlayoutBuffer, _Splice


def tone(n, f=200.0, rate=16_000, phase=0.0, amp=0.5):
    t = np.arange(n) / rate
    return (amp * np.sin(2 * np.pi * f * t + phase)).astype(np.float32)


def max_jump(x):
    return float(np.max(np.abs(np.diff(x))))


def test_continuous_audio_is_untouched():
    x = tone(16_000)
    js = JoinSmoother()
    out = np.concatenate([js.process(x[i:i + 2560]) for i in range(0, x.size, 2560)])
    assert np.array_equal(out, x) and js.fixed == 0


def test_misaligned_join_is_smoothed():
    a = tone(2560)
    b = tone(2560, phase=np.pi / 2)  # window that starts 90 degrees out: a hard step at the join
    raw = np.concatenate([a, b])
    js = JoinSmoother()
    out = np.concatenate([js.process(a), js.process(b)])
    assert js.fixed == 1
    natural = max_jump(tone(5120))  # largest sample-to-sample move of a clean 200 Hz tone
    assert max_jump(raw) > 5 * natural
    assert max_jump(out) < 2 * natural
    assert np.array_equal(out[2560 + 80:], b[80:])  # only the first 5 ms change


def test_reset_forgets_the_last_block():
    js = JoinSmoother()
    js.process(np.full(100, 0.8, np.float32))
    js.reset()
    y = js.process(np.zeros(100, np.float32))
    assert js.fixed == 0 and not y.any()


def test_splice_after_quiet_drop():
    sp = _Splice()
    sp.reset_to((0.30, 0.31))
    chunk = np.full(4800, -0.4, np.float32)
    out = sp.process(chunk)
    assert abs(out[0] - 0.32) < 1e-3 and out[-1] == -0.4 and not sp.pending


def test_playout_still_plays_everything_in_order():
    pb = PlayoutBuffer(prime_chunks=2, capacity_chunks=50, slack_chunks=None)
    x = tone(48_000, rate=48_000)
    pb.push(x)
    out = np.concatenate([pb.pull(480) for _ in range(100)])
    assert np.allclose(out, x, atol=1e-6)
