import numpy as np

from loki_engine.dsp import Decimator, Interpolator, float_to_pcm16, pcm16_to_float
from loki_engine.playout import PlayoutBuffer, CHUNK_SAMPLES


def tone(freq, rate, seconds, amp=0.5):
    t = np.arange(int(rate * seconds)) / rate
    return (amp * np.sin(2 * np.pi * freq * t)).astype(np.float32)


def level_db(x):
    return 20 * np.log10(np.sqrt(np.mean(x.astype(np.float64) ** 2)) + 1e-12)


def run_blocks(proc, x, block):
    return np.concatenate([proc.process(x[i:i + block]) for i in range(0, x.size, block)])


def test_decimator_passes_speech_band_and_kills_alias():
    d = Decimator()
    y = d.process(tone(1000, 48000, 1.0))
    assert y.size == 16000
    assert abs(level_db(y[200:]) - level_db(tone(1000, 16000, 1.0))) < 0.3
    # 10 kHz would alias to 6 kHz with naive decimation; must be strongly attenuated.
    y2 = Decimator().process(tone(10000, 48000, 1.0))
    assert level_db(y2[200:]) < level_db(tone(1000, 16000, 1.0)) - 60


def test_decimator_block_size_invariant():
    x = tone(440, 48000, 0.5) + tone(3000, 48000, 0.5, 0.2)
    ref = Decimator().process(x)
    for block in (480, 441, 1, 997):
        got = run_blocks(Decimator(), x, block)
        assert got.size == ref.size
        assert np.max(np.abs(got - ref)) < 1e-6


def test_interpolator_unity_and_images_low():
    x = tone(1000, 16000, 1.0)
    y = Interpolator().process(x)
    assert y.size == 48000
    assert abs(level_db(y[300:]) - level_db(x)) < 0.3
    spec = np.abs(np.fft.rfft(y[600:600 + 48000 // 2] * np.hanning(24000)))
    freqs = np.fft.rfftfreq(24000, 1 / 48000)
    main = spec[np.argmin(np.abs(freqs - 1000))]
    image = spec[np.argmin(np.abs(freqs - 15000))]  # first image of 1 kHz at 16k-1k
    assert 20 * np.log10(image / main) < -60


def test_interpolator_block_size_invariant():
    x = tone(700, 16000, 0.5)
    ref = Interpolator().process(x)
    got = run_blocks(Interpolator(), x, 2560 // 7)
    assert np.max(np.abs(got - ref)) < 1e-6


def test_pcm16_roundtrip():
    x = tone(500, 16000, 0.1)
    assert np.max(np.abs(pcm16_to_float(float_to_pcm16(x)) - x)) < 1e-4


def chunk(v):
    return np.full(CHUNK_SAMPLES, v, dtype=np.float32)


def test_playout_primes_then_plays_in_order():
    p = PlayoutBuffer(prime_chunks=5, slack_chunks=None)
    for i in range(4):
        p.push(chunk(i + 1))
    assert np.all(p.pull(CHUNK_SAMPLES) == 0)  # not primed yet
    assert p.stats.underruns == 0
    p.push(chunk(5))
    vals = [p.pull(CHUNK_SAMPLES)[0] for _ in range(5)]
    assert vals == [1, 2, 3, 4, 5]


def test_playout_burst_480ms_no_loss_no_underrun():
    """Worker-like 480 ms bursts every 480 ms, pulled in 10 ms device blocks."""
    p = PlayoutBuffer()
    burst = np.ones(int(48000 * 0.48), dtype=np.float32)
    out = []
    for step in range(100 * 60):  # 60 s of 10 ms callbacks
        if step % 48 == 0:
            p.push(burst)
        out.append(p.pull(480))
    assert p.stats.dropped_overflow == 0
    assert p.stats.underruns == 0
    played = np.concatenate(out)
    assert np.sum(played) > 0.95 * 125 * burst.size  # ~all bursts delivered
    print('governor drops', p.stats.dropped_latency, 'depth', p.stats.depth_chunks)


def test_playout_underrun_counts_and_reprimes():
    p = PlayoutBuffer(prime_chunks=2, slack_chunks=None)
    p.push(chunk(1)); p.push(chunk(2))
    p.pull(CHUNK_SAMPLES); p.pull(CHUNK_SAMPLES)
    assert np.all(p.pull(CHUNK_SAMPLES) == 0)
    assert p.stats.underruns == 1
    p.push(chunk(3))
    assert np.all(p.pull(CHUNK_SAMPLES) == 0)  # waiting for prime again
    assert p.stats.underruns == 1


def test_playout_overflow_drops_oldest():
    p = PlayoutBuffer(prime_chunks=1, capacity_chunks=3, slack_chunks=None)
    for i in range(5):
        p.push(chunk(i))
    assert p.stats.dropped_overflow == 2
    assert p.pull(CHUNK_SAMPLES)[0] == 2


def test_governor_trims_standing_delay_dropping_quietest():
    p = PlayoutBuffer(prime_chunks=1, slack_chunks=4, window_ticks=5)
    for i in range(10):
        p.push(chunk(0.5))
    p._q[6][:] = 0.01  # becomes one of the oldest three by the 5th tick
    start = len(p._q)
    for _ in range(5):
        p.push(chunk(0.5))  # keep the buffer topped up so depth never falls
        p.pull(CHUNK_SAMPLES)
    assert p.stats.dropped_latency == 1
    assert len(p._q) == start - 1
    assert all(c[0] != np.float32(0.01) for c in p._q)
