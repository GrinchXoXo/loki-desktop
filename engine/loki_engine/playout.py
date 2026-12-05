"""Paced playout buffer + latency governor (desktop port of TelegramCallSink).

The worker answers in ~480 ms bursts plus network jitter. A small queue with
drop-oldest destroys that (the old Android sink lost ~50 % of audio). Here the
audio device's own output callback is the pacer: it pulls one 100 ms chunk at
a time on the sound card clock.

Rules (claude/LOKI_AUDIO_LESSONS.md), v2 = the Android call sink after the
25-26 Nov pop fixes:
- start only after a prime (live: 5 chunks ~ 500 ms; recordings: 10);
- capacity 48 chunks for live audio, drop-oldest only above that (counted);
- silence only on a real underrun (counted), then re-prime to just 2 chunks
  (not the full prime), and fade the next chunk in over 10 ms (no click);
- latency governor: if the queue never fell below `slack` chunks during a
  `window`-tick period (2 s), drop the quietest of the oldest 3 chunks, but
  ONLY if it is quiet (a pause). Dropping speech cut 100 ms out of words:
  the "rushed", popping sound. With no quiet chunk near the head, wait.
- lag cap (v3, 30 Nov, OBS test showed 4 s of queue after network hiccups):
  when the queue is well above `slack`, check every 0.5 s instead of 2 s
  (still quiet chunks only); and above `max_lag` chunks drop the oldest audio
  outright, speech or not, then fade in. A short cut beats seconds of delay.
- Before the first prime the output is silence: callers rely on this to keep
  the real voice muted until converted audio arrives.

Thread-safe: push() from the network thread, pull() from the audio callback.
"""

from __future__ import annotations

import threading
from collections import deque
from dataclasses import dataclass, asdict

import numpy as np

from .dsp import DEVICE_RATE

CHUNK_MS = 100
CHUNK_SAMPLES = DEVICE_RATE * CHUNK_MS // 1000  # 4800 @ 48 kHz
LIVE_PRIME_CHUNKS = 5
RECORDING_PRIME_CHUNKS = 10
CAPACITY_CHUNKS = 48
LIVE_SLACK_CHUNKS = 4
WINDOW_TICKS = 20  # 20 x 100 ms = 2 s
REPRIME_CHUNKS = 2
FADE_SAMPLES = 480  # 10 ms @ 48 kHz
FAST_EXCESS_CHUNKS = 3  # this far above slack: govern every 0.5 s, not every 2 s
FAST_WINDOW_TICKS = 5
QUIET_MEAN_ABS = 330 / 32768  # mean |sample| of a pause (Android: 330 on int16)


@dataclass
class PlayoutStats:
    chunks_in: int = 0
    chunks_played: int = 0
    underruns: int = 0
    dropped_overflow: int = 0
    dropped_latency: int = 0
    depth_chunks: int = 0
    max_depth_chunks: int = 0
    primed: bool = False

    def as_dict(self) -> dict:
        return asdict(self)


class PlayoutBuffer:
    def __init__(
        self,
        prime_chunks: int = LIVE_PRIME_CHUNKS,
        capacity_chunks: int = CAPACITY_CHUNKS,
        slack_chunks: int | None = LIVE_SLACK_CHUNKS,
        window_ticks: int = WINDOW_TICKS,
        chunk_samples: int = CHUNK_SAMPLES,
        max_lag_chunks: int | None = None,
    ):
        self.prime = prime_chunks
        self.capacity = capacity_chunks
        self.slack = slack_chunks  # None disables the governor
        self.window = window_ticks
        self.n = chunk_samples
        self.max_lag = max_lag_chunks  # None disables the hard cap
        self._lock = threading.Lock()
        self._q: deque[np.ndarray] = deque()
        self._framing = np.zeros(chunk_samples, dtype=np.float32)
        self._framing_len = 0
        self._cur: np.ndarray | None = None
        self._cur_pos = 0
        self._primed = False
        self._ever_primed = False
        self._need_fade = False
        self._splice = _Splice()
        self._last_out = (0.0, 0.0)
        self._gov_ticks = 0
        self._gov_min = 1 << 30
        self.stats = PlayoutStats()

    # ---- producer side -------------------------------------------------
    def push(self, samples: np.ndarray) -> None:
        samples = np.asarray(samples, dtype=np.float32).reshape(-1)
        with self._lock:
            pos = 0
            while pos < samples.size:
                take = min(samples.size - pos, self.n - self._framing_len)
                self._framing[self._framing_len:self._framing_len + take] = samples[pos:pos + take]
                self._framing_len += take
                pos += take
                if self._framing_len == self.n:
                    self._offer_locked(self._framing.copy())
                    self._framing_len = 0

    def _offer_locked(self, chunk: np.ndarray) -> None:
        self.stats.chunks_in += 1
        self._q.append(chunk)
        while len(self._q) > self.capacity:
            self._q.popleft()
            self.stats.dropped_overflow += 1
        self.stats.max_depth_chunks = max(self.stats.max_depth_chunks, len(self._q))

    # ---- consumer side (audio callback) --------------------------------
    def pull(self, frames: int) -> np.ndarray:
        out = np.empty(frames, dtype=np.float32)
        filled = 0
        with self._lock:
            while filled < frames:
                if self._cur is None or self._cur_pos >= self._cur.size:
                    self._cur = self._tick_locked()
                    self._cur_pos = 0
                take = min(frames - filled, self._cur.size - self._cur_pos)
                out[filled:filled + take] = self._cur[self._cur_pos:self._cur_pos + take]
                self._cur_pos += take
                filled += take
            self.stats.depth_chunks = len(self._q)
            self.stats.primed = self._primed
        return out

    def _tick_locked(self) -> np.ndarray:
        if not self._primed:
            need = min(REPRIME_CHUNKS, self.prime) if self._ever_primed else self.prime
            if len(self._q) < need:
                return np.zeros(self.n, dtype=np.float32)  # priming / re-priming: silence, not an underrun
            self._primed = True
            self._ever_primed = True
        if not self._q:
            self.stats.underruns += 1
            self._primed = False  # re-prime (2 chunks) so the next burst is not chopped again
            self._need_fade = True
            self._reset_governor()
            return np.zeros(self.n, dtype=np.float32)
        self._govern_locked()
        self.stats.chunks_played += 1
        chunk = self._q.popleft()
        if self._splice.pending:
            chunk = self._splice.process(chunk)
        if self._need_fade:
            self._need_fade = False
            chunk = chunk.copy()
            k = min(FADE_SAMPLES, chunk.size)
            chunk[:k] *= np.arange(1, k + 1, dtype=np.float32) / (k + 1)
        if chunk.size >= 2:
            self._last_out = (float(chunk[-2]), float(chunk[-1]))
        return chunk

    def _govern_locked(self) -> None:
        if self.slack is None:
            return
        if self.max_lag is not None and len(self._q) > self.max_lag:
            while len(self._q) > self.max_lag:  # hard cap: cut the oldest audio, then fade in
                self._q.popleft()
                self.stats.dropped_latency += 1
            self._need_fade = True
            self._reset_governor()
            return
        self._gov_min = min(self._gov_min, len(self._q))
        self._gov_ticks += 1
        far_behind = self._gov_min > self.slack + FAST_EXCESS_CHUNKS
        if self._gov_ticks < (min(FAST_WINDOW_TICKS, self.window) if far_behind else self.window):
            return
        if self._gov_min > self.slack and len(self._q) >= 1:
            head = [self._q[i] for i in range(min(3, len(self._q)))]
            energy = [float(np.mean(np.abs(c[::8]))) for c in head]
            i = int(np.argmin(energy))
            if energy[i] <= QUIET_MEAN_ABS:
                del self._q[i]
                self.stats.dropped_latency += 1
                self._splice.reset_to(self._last_out)  # blend the cut on the next chunk
        self._reset_governor()

    def _reset_governor(self) -> None:
        self._gov_ticks = 0
        self._gov_min = 1 << 30

    def depth_ms(self) -> int:
        with self._lock:
            return len(self._q) * CHUNK_MS + (0 if self._cur is None else
                                              (self._cur.size - self._cur_pos) * 1000 // DEVICE_RATE)

    def clear(self) -> None:
        with self._lock:
            self._q.clear()
            self._framing_len = 0
            self._cur = None
            self._primed = False
            self._reset_governor()


class _Splice:
    """One-shot de-click after the governor removes a chunk from the middle of the stream."""

    RAMP = 240  # 5 ms at 48 kHz
    THRESHOLD = 0.02

    def __init__(self):
        self.pending = False
        self._prev = self._last = 0.0

    def reset_to(self, last_two: tuple[float, float]) -> None:
        self._prev, self._last = last_two
        self.pending = True

    def process(self, chunk: np.ndarray) -> np.ndarray:
        self.pending = False
        if chunk.size == 0:
            return chunk
        step = float(chunk[0]) - (self._last + (self._last - self._prev))
        if abs(step) <= self.THRESHOLD:
            return chunk
        chunk = chunk.copy()
        k = min(self.RAMP, chunk.size)
        chunk[:k] -= step * (0.5 + 0.5 * np.cos(np.linspace(0, np.pi, k))).astype(np.float32)
        return chunk
