import sys, os
sys.path.insert(0, os.path.dirname(__file__))


import asyncio as _asyncio
import time as _time


class Pacer:
    """Real-time pacing that survives coarse timers.

    Windows wakes asyncio sleepers on a ~15.6 ms tick, so `await asyncio.sleep(0.01)` in a loop
    runs at ~64% speed. Sleeping until absolute deadlines (and catching up when late) keeps the
    long-run rate exact on every OS.
    """

    def __init__(self, period: float):
        self.period, self.t0, self.n = period, None, 0

    async def tick(self):
        if self.t0 is None:
            self.t0 = _time.monotonic()
        self.n += 1
        delay = self.t0 + self.n * self.period - _time.monotonic()
        if delay > 0:
            await _asyncio.sleep(delay)


if os.environ.get("LOKI_SIM_COARSE_TIMER"):  # reproduce Windows timer behaviour on Linux/macOS
    import _coarse_timer  # noqa: F401
