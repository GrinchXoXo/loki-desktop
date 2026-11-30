# Simulates the Windows ~15.6 ms timer tick for asyncio.sleep. Enabled by LOKI_SIM_COARSE_TIMER=1 (see conftest.py).
# Simulate Windows' 15.6 ms timer: every asyncio.sleep(d>0) lasts ceil(d/15.625ms)*15.625ms (min one tick).
import asyncio, math
_orig = asyncio.sleep
TICK = 0.015625
async def coarse(d, result=None):
    if d and d > 0:
        d = max(1, math.ceil(d / TICK)) * TICK
    return await _orig(d, result)
asyncio.sleep = coarse
