"""Streaming resamplers for the Loki pipeline (48 kHz device <-> 16 kHz engine).

Ported from the Android client (see claude/LOKI_AUDIO_LESSONS.md):
- 48k -> 16k: low-pass FIRST (63-tap Blackman windowed sinc, cutoff 0.45 * 16 kHz
  = 7.2 kHz), keep a global decimation phase, carry filter history across
  blocks. Raw every-3rd-sample decimation aliases (harsh); dropping partial
  frames shifts samples (crackle).
- 16k -> 48k: polyphase interpolation with the same filter, each phase
  normalised to unity DC. Linear interpolation leaves images only ~10 dB down.

Both classes are stateful: feed any block size, output is continuous.
Reference: android-client UpstreamCaptureSource.lowPassTaps, PcmStereoUpSampler.
"""

from __future__ import annotations

import numpy as np

DEVICE_RATE = 48_000
ENGINE_RATE = 16_000
FACTOR = DEVICE_RATE // ENGINE_RATE  # 3


def lowpass_taps(rate_in: int, rate_out: int, num_taps: int = 63) -> np.ndarray:
    """Blackman-windowed sinc, cutoff 0.45 * min rate, unity DC. Same as Android."""
    fc = 0.45 * min(rate_in, rate_out) / max(rate_in, rate_out)
    m = num_taps - 1
    n = np.arange(num_taps, dtype=np.float64)
    x = n - m / 2.0
    with np.errstate(invalid="ignore", divide="ignore"):
        sinc = np.where(x == 0.0, 2 * fc, np.sin(2 * np.pi * fc * x) / (np.pi * x))
    w = 0.42 - 0.5 * np.cos(2 * np.pi * n / m) + 0.08 * np.cos(4 * np.pi * n / m)
    h = sinc * w
    return h / h.sum()


class Decimator:
    """Stateful 48 kHz -> 16 kHz (factor 3) anti-aliased decimator. float32 in/out."""

    def __init__(self, factor: int = FACTOR, num_taps: int = 63):
        self.factor = factor
        self.taps = lowpass_taps(DEVICE_RATE, DEVICE_RATE // factor, num_taps).astype(np.float64)
        self._hist = np.zeros(num_taps - 1, dtype=np.float64)
        self._phase = 0  # index (mod factor) of the next input sample in the global stream

    def process(self, x: np.ndarray) -> np.ndarray:
        x = np.asarray(x, dtype=np.float64).reshape(-1)
        if x.size == 0:
            return np.zeros(0, dtype=np.float32)
        buf = np.concatenate([self._hist, x])
        # 'valid' gives exactly one filtered value per input sample of x.
        filtered = np.convolve(buf, self.taps[::-1], mode="valid")
        first = (-self._phase) % self.factor
        y = filtered[first:: self.factor]
        self._phase = (self._phase + x.size) % self.factor
        self._hist = buf[-(self.taps.size - 1):]
        return y.astype(np.float32)


class Interpolator:
    """Stateful 16 kHz -> 48 kHz (factor 3) polyphase interpolator. float32 in/out."""

    def __init__(self, factor: int = FACTOR, num_taps: int = 63):
        self.factor = factor
        h = lowpass_taps(DEVICE_RATE, DEVICE_RATE // factor, num_taps)
        # Normalise each polyphase branch to unity DC (= overall gain `factor`).
        for p in range(factor):
            h[p::factor] = h[p::factor] / h[p::factor].sum()
        self.taps = h
        self._hist = np.zeros(num_taps - 1, dtype=np.float64)

    def process(self, x: np.ndarray) -> np.ndarray:
        x = np.asarray(x, dtype=np.float64).reshape(-1)
        if x.size == 0:
            return np.zeros(0, dtype=np.float32)
        z = np.zeros(x.size * self.factor, dtype=np.float64)
        z[:: self.factor] = x
        buf = np.concatenate([self._hist, z])
        y = np.convolve(buf, self.taps[::-1], mode="valid")
        self._hist = buf[-(self.taps.size - 1):]
        return y.astype(np.float32)


def float_to_pcm16(x: np.ndarray) -> bytes:
    return (np.clip(x, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()


def pcm16_to_float(b: bytes) -> np.ndarray:
    return (np.frombuffer(b, dtype="<i2").astype(np.float32) / 32768.0)


def rms(x: np.ndarray) -> float:
    return float(np.sqrt(np.mean(np.square(x, dtype=np.float64)))) if x.size else 0.0
