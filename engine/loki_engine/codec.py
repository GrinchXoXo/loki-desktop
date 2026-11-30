"""Opus for the engine <-> worker link (same wire format as the Android app).

One audio_chunk payload (pcm_data, base64) is a sequence of
    uint16 LE  packet length N (1..1275)
    N bytes    one Opus packet = exactly 20 ms (320 samples @ 16 kHz mono)

Two backends, picked at runtime:
- libopus through ctypes (system libopus, or opus.dll / libopus-0.dll next to
  this package or on PATH): encodes 16 kHz and decodes back to 16 kHz.
- PyAV (``pip install av``; its Windows/macOS/Linux wheels bundle FFmpeg with
  libopus): encodes 16 kHz, decodes straight to 48 kHz. Decoding at 48 kHz
  skips the engine's 16k -> 48k interpolation, which is a small quality win.
When neither loads, the engine falls back to plain PCM16 and the worker
accepts that too.
"""
from __future__ import annotations

import ctypes
import ctypes.util
import fractions
import os
import struct
from pathlib import Path

import numpy as np

ENCODING = "opus"
RATE = 16_000
FRAME = 320  # 20 ms
CALL_BITRATE = 32_000
MAX_PACKET = 1275

_OPUS_APPLICATION_VOIP = 2048
_SET_BITRATE = 4002
_SET_COMPLEXITY = 4010
_SET_SIGNAL = 4024
_SIGNAL_VOICE = 3001


def pack(packets) -> bytes:
    return b"".join(struct.pack("<H", len(p)) + p for p in packets)


def unpack(data: bytes) -> list[bytes]:
    out, i = [], 0
    while i + 2 <= len(data):
        (n,) = struct.unpack_from("<H", data, i)
        i += 2
        if n == 0 or i + n > len(data):
            raise ValueError("truncated opus frame")
        out.append(data[i:i + n])
        i += n
    if i != len(data):
        raise ValueError("trailing bytes in opus payload")
    return out


# ---- ctypes libopus ------------------------------------------------------

_lib = None
_lib_tried = False


def _load_lib():
    global _lib, _lib_tried
    if _lib_tried:
        return _lib
    _lib_tried = True
    here = Path(__file__).resolve().parent
    names = [ctypes.util.find_library("opus"), "libopus.so.0", "libopus.dylib",
             str(here / "opus.dll"), str(here / "libopus-0.dll"), "opus.dll", "libopus-0.dll"]
    for n in names:
        if not n:
            continue
        try:
            lib = ctypes.CDLL(n)
            lib.opus_encoder_create.restype = ctypes.c_void_p
            lib.opus_encoder_create.argtypes = [ctypes.c_int32, ctypes.c_int, ctypes.c_int, ctypes.POINTER(ctypes.c_int)]
            lib.opus_encode.restype = ctypes.c_int32
            lib.opus_encode.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int, ctypes.c_char_p, ctypes.c_int32]
            lib.opus_decoder_create.restype = ctypes.c_void_p
            lib.opus_decoder_create.argtypes = [ctypes.c_int32, ctypes.c_int, ctypes.POINTER(ctypes.c_int)]
            lib.opus_decode.restype = ctypes.c_int
            lib.opus_decode.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int32, ctypes.c_char_p, ctypes.c_int, ctypes.c_int]
            lib.opus_encoder_destroy.argtypes = [ctypes.c_void_p]
            lib.opus_decoder_destroy.argtypes = [ctypes.c_void_p]
            _lib = lib
            return lib
        except (OSError, AttributeError):
            continue
    return None


def _have_av() -> bool:
    try:
        import av  # noqa: F401
        return "libopus" in av.codecs_available
    except Exception:
        return False


def backend() -> str | None:
    """'libopus', 'pyav' or None (no Opus: use PCM16)."""
    if os.environ.get("LOKI_NO_OPUS"):
        return None
    forced = os.environ.get("LOKI_OPUS_BACKEND")  # tests / debugging: "pyav" or "libopus"
    if forced == "pyav":
        return "pyav" if _have_av() else None
    if _load_lib() is not None:
        return "libopus"
    if _have_av():
        return "pyav"
    return None


class Encoder:
    """PCM16 mono 16 kHz bytes -> framed Opus packets. Keeps a carry so any
    chunk length works; the engine always sends 2560 samples (8 packets)."""

    def __init__(self, bitrate: int = CALL_BITRATE):
        self.kind = backend()
        self._carry = b""
        if self.kind == "libopus":
            err = ctypes.c_int(0)
            self._st = _lib.opus_encoder_create(RATE, 1, _OPUS_APPLICATION_VOIP, ctypes.byref(err))
            if err.value != 0 or not self._st:
                raise RuntimeError(f"opus_encoder_create failed: {err.value}")
            for req, val in ((_SET_BITRATE, bitrate), (_SET_SIGNAL, _SIGNAL_VOICE), (_SET_COMPLEXITY, 8)):
                _lib.opus_encoder_ctl(ctypes.c_void_p(self._st), ctypes.c_int(req), ctypes.c_int32(val))
            self._buf = ctypes.create_string_buffer(MAX_PACKET)
        elif self.kind == "pyav":
            import av
            c = av.CodecContext.create("libopus", "w")
            c.sample_rate, c.layout, c.format, c.bit_rate = RATE, "mono", "s16", bitrate
            c.options = {"application": "voip", "frame_duration": "20"}
            c.open()
            self._ctx, self._pts = c, 0
        else:
            raise RuntimeError("Opus is not available (install the 'av' package)")

    def encode(self, pcm: bytes) -> bytes:
        data = self._carry + pcm
        fb = FRAME * 2
        full = len(data) - len(data) % fb
        self._carry = data[full:]
        packets: list[bytes] = []
        for off in range(0, full, fb):
            frame = data[off:off + fb]
            if self.kind == "libopus":
                n = _lib.opus_encode(self._st, frame, FRAME, self._buf, MAX_PACKET)
                if n < 0:
                    raise RuntimeError(f"opus_encode failed: {n}")
                packets.append(self._buf.raw[:n])
            else:
                import av
                f = av.AudioFrame.from_ndarray(np.frombuffer(frame, "<i2").reshape(1, -1), format="s16", layout="mono")
                f.sample_rate, f.pts, f.time_base = RATE, self._pts, fractions.Fraction(1, RATE)
                self._pts += FRAME
                packets += [bytes(p) for p in self._ctx.encode(f)]
        return pack(packets)

    def close(self):
        if self.kind == "libopus" and getattr(self, "_st", None):
            _lib.opus_encoder_destroy(self._st)
            self._st = None


class Decoder:
    """Framed Opus packets -> float32 mono samples, plus the rate they are at
    (16 kHz with libopus, 48 kHz with PyAV)."""

    def __init__(self):
        self.kind = backend()
        if self.kind == "libopus":
            err = ctypes.c_int(0)
            self._st = _lib.opus_decoder_create(RATE, 1, ctypes.byref(err))
            if err.value != 0 or not self._st:
                raise RuntimeError(f"opus_decoder_create failed: {err.value}")
            self._out = ctypes.create_string_buffer(RATE * 120 // 1000 * 2)
            self.rate = RATE
        elif self.kind == "pyav":
            import av
            self._ctx = av.CodecContext.create("libopus", "r")
            self._ctx.sample_rate, self._ctx.layout = 48_000, "mono"
            self.rate = 48_000
        else:
            raise RuntimeError("Opus is not available (install the 'av' package)")

    def decode(self, data: bytes) -> np.ndarray:
        parts: list[np.ndarray] = []
        for p in unpack(data):
            if self.kind == "libopus":
                n = _lib.opus_decode(self._st, p, len(p), self._out, RATE * 120 // 1000, 0)
                if n < 0:
                    raise ValueError(f"opus_decode failed: {n}")
                parts.append(np.frombuffer(self._out.raw[:n * 2], "<i2").astype(np.float32) / 32768.0)
            else:
                import av
                for fr in self._ctx.decode(av.Packet(p)):
                    a = fr.to_ndarray().reshape(-1)
                    parts.append(a.astype(np.float32) / 32768.0 if a.dtype == np.int16 else a.astype(np.float32))
        return np.concatenate(parts) if parts else np.zeros(0, np.float32)

    def close(self):
        if self.kind == "libopus" and getattr(self, "_st", None):
            _lib.opus_decoder_destroy(self._st)
            self._st = None
