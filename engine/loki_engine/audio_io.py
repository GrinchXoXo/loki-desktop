"""Audio devices and streams (PortAudio via sounddevice; WASAPI preferred on Windows).

All device streams run at 48 kHz float32; mono internally. The capture callback
hands blocks to an asyncio queue; the output callback pulls from a PlayoutBuffer,
so the sound card clock paces playout.
"""

from __future__ import annotations

import asyncio
import threading
from dataclasses import dataclass

import numpy as np

from .dsp import DEVICE_RATE, rms
from .playout import PlayoutBuffer

BLOCK = 480  # 10 ms
HOSTAPI_PREFERENCE = ("Windows WASAPI", "MME", "Windows DirectSound", "Windows WDM-KS")
CABLE_OUTPUT_HINT = "CABLE Input"  # VB-CABLE: Loki plays INTO "CABLE Input"; apps use "CABLE Output" as mic


def _sd():
    import sounddevice as sd  # imported lazily so tests run without PortAudio

    return sd


@dataclass
class Device:
    index: int
    name: str
    hostapi: str
    max_in: int
    max_out: int
    default_rate: float

    @property
    def is_cable(self) -> bool:
        n = self.name.lower()
        return "vb-audio" in n or n.startswith("cable ")


def list_devices() -> list[Device]:
    sd = _sd()
    apis = sd.query_hostapis()
    out = []
    for i, d in enumerate(sd.query_devices()):
        out.append(Device(i, d["name"], apis[d["hostapi"]]["name"], d["max_input_channels"],
                          d["max_output_channels"], d["default_samplerate"]))
    return out


class DeviceError(RuntimeError):
    pass


def _rank(d: Device) -> int:
    try:
        return HOSTAPI_PREFERENCE.index(d.hostapi)
    except ValueError:
        return len(HOSTAPI_PREFERENCE)


def find_device(spec: str | int | None, kind: str) -> Device:
    """kind = 'input' | 'output'. spec = index, name substring, or None for the default."""
    devs = [d for d in list_devices() if (d.max_in if kind == "input" else d.max_out) > 0]
    if not devs:
        raise DeviceError(f"No audio {kind} devices found.")
    if spec is None or spec == "" or spec == "default":
        sd = _sd()
        default_idx = sd.default.device[0 if kind == "input" else 1]
        # Map the default (often MME) onto the same-named WASAPI device when possible.
        base = next((d for d in devs if d.index == default_idx), devs[0])
        same = [d for d in devs if d.name.split(" (")[0] == base.name.split(" (")[0]]
        return sorted(same or [base], key=_rank)[0]
    if isinstance(spec, int) or str(spec).isdigit():
        idx = int(spec)
        for d in devs:
            if d.index == idx:
                return d
        raise DeviceError(f"No {kind} device with index {idx}. Run:  loki-engine devices")
    needle = str(spec).lower()
    matches = [d for d in devs if needle in d.name.lower()]
    if not matches:
        hint = ""
        if "cable" in needle:
            hint = " VB-CABLE is not installed: get it from https://vb-audio.com/Cable/ and reboot."
        raise DeviceError(f"No {kind} device matching '{spec}'.{hint} Run:  loki-engine devices")
    return sorted(matches, key=_rank)[0]


def _extra(dev: Device):
    if dev.hostapi != "Windows WASAPI":
        return None
    sd = _sd()
    try:
        return sd.WasapiSettings(auto_convert=True)  # let Windows resample to/from 48 kHz
    except TypeError:
        return None


class Capture:
    """Mic -> asyncio.Queue of mono float32 48 kHz blocks."""

    def __init__(self, dev: Device, loop: asyncio.AbstractEventLoop, queue: asyncio.Queue, max_queue_blocks: int = 500):
        self.dev = dev
        self.loop = loop
        self.queue = queue
        self.max_queue = max_queue_blocks
        self.level = 0.0
        self.overflows = 0
        self.dropped_blocks = 0
        self._stream = None
        self.channels = max(1, min(2, dev.max_in))

    def _cb(self, indata, frames, time_info, status):
        if status and status.input_overflow:
            self.overflows += 1
        mono = indata.mean(axis=1) if indata.shape[1] > 1 else indata[:, 0]
        mono = mono.astype(np.float32, copy=True)
        self.level = 0.8 * self.level + 0.2 * rms(mono)
        if self.queue.qsize() >= self.max_queue:
            self.dropped_blocks += 1
            return
        self.loop.call_soon_threadsafe(self.queue.put_nowait, mono)

    def start(self):
        sd = _sd()
        try:
            self._stream = sd.InputStream(device=self.dev.index, samplerate=DEVICE_RATE, channels=self.channels,
                                          dtype="float32", blocksize=BLOCK, latency="low",
                                          extra_settings=_extra(self.dev), callback=self._cb)
            self._stream.start()
        except Exception as e:
            raise DeviceError(f"Can't open microphone '{self.dev.name}' ({self.dev.hostapi}): {e}. "
                              "Check Windows Settings > Privacy > Microphone, or pick another input.") from e

    def stop(self):
        if self._stream is not None:
            try:
                self._stream.stop()
                self._stream.close()
            finally:
                self._stream = None


class Playback:
    """PlayoutBuffer -> output device (VB-CABLE, or speakers/headphones for monitoring)."""

    def __init__(self, dev: Device, buffer: PlayoutBuffer, gain: float = 1.0):
        self.dev = dev
        self.buffer = buffer
        self.gain = gain
        self.level = 0.0
        self.underflows = 0
        self.channels = max(1, min(2, dev.max_out))
        self._stream = None
        self._lock = threading.Lock()

    def _cb(self, outdata, frames, time_info, status):
        if status and status.output_underflow:
            self.underflows += 1
        x = self.buffer.pull(frames)
        if self.gain != 1.0:
            x = x * self.gain
        self.level = 0.8 * self.level + 0.2 * rms(x)
        outdata[:] = x[:, None]

    def start(self):
        sd = _sd()
        try:
            self._stream = sd.OutputStream(device=self.dev.index, samplerate=DEVICE_RATE, channels=self.channels,
                                           dtype="float32", blocksize=BLOCK, latency="low",
                                           extra_settings=_extra(self.dev), callback=self._cb)
            self._stream.start()
        except Exception as e:
            raise DeviceError(f"Can't open output '{self.dev.name}' ({self.dev.hostapi}): {e}") from e

    def stop(self):
        if self._stream is not None:
            try:
                self._stream.stop()
                self._stream.close()
            finally:
                self._stream = None
