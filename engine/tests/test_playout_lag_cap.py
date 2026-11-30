"""v3 lag cap: after a network hiccup the queue must come back down fast (OBS test, 30 Nov: 4 s of queue)."""
import asyncio
import threading

import numpy as np

from loki_engine import bridge as B
from loki_engine.playout import CHUNK_SAMPLES, PlayoutBuffer

SPEECH = np.full(CHUNK_SAMPLES, 0.2, np.float32)  # loud: the governor may not trim it
QUIET = np.zeros(CHUNK_SAMPLES, np.float32)


def test_hard_cap_cuts_backlog_even_during_speech():
    b = PlayoutBuffer(prime_chunks=3, slack_chunks=2, max_lag_chunks=7)
    for _ in range(40):  # a 4 s burst arrives at once
        b.push(SPEECH)
    b.pull(CHUNK_SAMPLES)
    assert b.stats.depth_chunks <= 7
    assert b.stats.dropped_latency >= 32


def test_fast_drain_of_quiet_backlog():
    b = PlayoutBuffer(prime_chunks=3, slack_chunks=2, max_lag_chunks=None)
    for _ in range(12):
        b.push(QUIET)
    for _ in range(20):  # 2 s of playback with steady input
        b.push(QUIET)
        b.pull(CHUNK_SAMPLES)
    # old governor: 1 chunk per 2 s. Fast mode drains several in the same time.
    assert b.stats.dropped_latency >= 3


def test_no_cap_by_default_keeps_old_behaviour():
    b = PlayoutBuffer(prime_chunks=3, slack_chunks=2)
    for _ in range(20):
        b.push(SPEECH)
    b.pull(CHUNK_SAMPLES)
    assert b.stats.dropped_latency == 0


def test_status_from_worker_thread_is_written_on_the_loop():
    written = []

    class W:
        def is_closing(self):
            return False

        def write(self, data):
            written.append(threading.get_ident())

    async def main():
        br = B.ObsBridge(lambda *a: None, lambda: [], None)
        br._loop, br._loop_thread = asyncio.get_running_loop(), threading.get_ident()
        br._writer = W()
        await asyncio.to_thread(br.set_state, "waking", "Waking up")
        await asyncio.sleep(0.05)
        return br._loop_thread

    loop_thread = asyncio.run(main())
    assert written and all(t == loop_thread for t in written)
