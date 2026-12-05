"""Turn a recording or an audio file into a Loki reference voice.

The server only accepts WAV, mono, 16 kHz, PCM16, 45-60 s (the same contract
as the Android app's "Create voice"). This module does that conversion on the
user's PC so plugin-only users never need the phone app:

    prepare(samples, rate)  -> PreparedVoice   (resample, trim silence, level, check length)
    load_file(path)         -> (samples, rate) (WAV with the stdlib; anything else through PyAV)
    record(seconds, dev)    -> (samples, rate) (mic via sounddevice)

Nothing here touches the live conversion path.
"""
from __future__ import annotations

import io
import time
import wave
from dataclasses import dataclass
from pathlib import Path

import numpy as np

TARGET_RATE = 16_000
MIN_SECONDS = 45.0
MAX_SECONDS = 60.0
RECORD_SECONDS = 55
SILENCE_DB = -45.0
PEAK_TARGET = 0.89  # about -1 dBFS

READING_SCRIPT = (
    "Read this out loud in your normal voice, at your normal speed. If you finish early, start again from the top.\n\n"
    "  Good morning, and thank you for joining me today. I want to talk about something simple: how small habits\n"
    "  change a whole year. Every morning I make a cup of tea, open the window, and write down three things I\n"
    "  want to get done. Some days I finish all three, and some days I finish none. That's fine. What matters is\n"
    "  that I keep showing up. Last month I started walking for twenty minutes after lunch. At first it felt like\n"
    "  a waste of time, but now it's the best part of my day. I come back with clearer ideas, and I sleep better\n"
    "  at night. So here's my question for you: what is one small thing you could start this week? It doesn't\n"
    "  have to be big. It only has to be something you'll actually do. Write it down, tell a friend, and try it\n"
    "  for seven days. Then come back and tell me how it went. I'd love to hear about it.\n"
)


class VoicePrepError(ValueError):
    pass


@dataclass
class PreparedVoice:
    wav: bytes          # WAV, mono, 16 kHz, PCM16
    seconds: float
    peak_db: float      # before levelling
    trimmed_s: float    # silence removed from the ends


def _to_mono(x: np.ndarray) -> np.ndarray:
    x = np.asarray(x, dtype=np.float32)
    if x.ndim == 2:
        x = x.mean(axis=1) if x.shape[1] <= 8 else x.mean(axis=0)
    return x


def resample(x: np.ndarray, src: int, dst: int = TARGET_RATE) -> np.ndarray:
    """Linear-phase-free but artefact-safe for speech: low-pass by averaging, then linear interpolation."""
    if src == dst or len(x) == 0:
        return x.astype(np.float32)
    if src > dst:
        k = max(1, int(round(src / dst)))
        if k > 1:  # crude anti-alias box filter before decimation
            x = np.convolve(x, np.ones(k, dtype=np.float32) / k, mode="same")
    n = int(len(x) * dst / src)
    t = np.arange(n, dtype=np.float64) * (src / dst)
    return np.interp(t, np.arange(len(x)), x).astype(np.float32)


def _trim_silence(x: np.ndarray, rate: int) -> tuple[np.ndarray, float]:
    win = max(1, rate // 50)  # 20 ms
    n = len(x) // win
    if n == 0:
        return x, 0.0
    frames = x[: n * win].reshape(n, win)
    db = 20 * np.log10(np.sqrt((frames ** 2).mean(axis=1)) + 1e-9)
    loud = np.where(db > SILENCE_DB)[0]
    if len(loud) == 0:
        raise VoicePrepError("The recording is silent. Check the microphone and try again.")
    pad = 10  # keep 200 ms around speech
    a = max(0, loud[0] - pad) * win
    b = min(len(x), (loud[-1] + 1 + pad) * win)
    return x[a:b], (len(x) - (b - a)) / rate


def prepare(samples: np.ndarray, rate: int) -> PreparedVoice:
    x = resample(_to_mono(samples), rate, TARGET_RATE)
    x, trimmed = _trim_silence(x, TARGET_RATE)
    peak = float(np.max(np.abs(x))) if len(x) else 0.0
    peak_db = 20 * np.log10(peak + 1e-9)
    if peak_db < -30:
        raise VoicePrepError("The recording is too quiet. Move closer to the microphone or raise its level.")
    if np.mean(np.abs(x) > 0.99) > 0.001:
        raise VoicePrepError("The recording is clipping (too loud). Lower the microphone level and try again.")
    seconds = len(x) / TARGET_RATE
    if seconds < MIN_SECONDS:
        raise VoicePrepError(f"Only {seconds:.0f} s of speech. Loki needs at least {MIN_SECONDS:.0f} s "
                             f"(aim for about {RECORD_SECONDS} s).")
    if seconds > MAX_SECONDS:
        x = x[: int(MAX_SECONDS * TARGET_RATE)]
        # fade the cut so it doesn't click
        f = int(0.05 * TARGET_RATE)
        x[-f:] *= np.linspace(1, 0, f, dtype=np.float32)
        seconds = MAX_SECONDS
    x = x * (PEAK_TARGET / peak)
    pcm = np.clip(x * 32767, -32768, 32767).astype("<i2").tobytes()
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(TARGET_RATE)
        w.writeframes(pcm)
    return PreparedVoice(wav=buf.getvalue(), seconds=seconds, peak_db=peak_db, trimmed_s=trimmed)


def load_file(path: str | Path) -> tuple[np.ndarray, int]:
    p = Path(path).expanduser()
    if not p.is_file():
        raise VoicePrepError(f"File not found: {p}")
    try:
        with wave.open(str(p), "rb") as w:
            if w.getsampwidth() == 2:
                ch, rate = w.getnchannels(), w.getframerate()
                a = np.frombuffer(w.readframes(w.getnframes()), dtype="<i2").astype(np.float32) / 32768
                return a.reshape(-1, ch), rate
    except (wave.Error, EOFError):
        pass
    try:  # mp3, m4a, ogg, flac, 24/32-bit wav, video files...
        import av
    except ImportError as e:  # pragma: no cover
        raise VoicePrepError("Only 16-bit WAV files work without PyAV. Run tools\\setup-engine.ps1 again.") from e
    try:
        with av.open(str(p)) as c:
            stream = next((s for s in c.streams if s.type == "audio"), None)
            if stream is None:
                raise VoicePrepError("That file has no audio.")
            rs = av.AudioResampler(format="flt", layout="mono", rate=TARGET_RATE)
            parts = []
            for frame in c.decode(stream):
                for f in rs.resample(frame):
                    parts.append(f.to_ndarray().reshape(-1))
            for f in rs.resample(None):
                parts.append(f.to_ndarray().reshape(-1))
    except VoicePrepError:
        raise
    except Exception as e:
        raise VoicePrepError(f"Couldn't read {p.name}: {e}") from e
    if not parts:
        raise VoicePrepError("That file has no audio.")
    return np.concatenate(parts).astype(np.float32), TARGET_RATE


def record(seconds: int, device_index: int | None = None, on_tick=None) -> tuple[np.ndarray, int]:
    """Blocking mic recording at 48 kHz mono float32. on_tick(elapsed_s, level_0_1) about 5x a second."""
    import sounddevice as sd

    rate = 48_000
    chunks: list[np.ndarray] = []
    level = [0.0]

    def cb(indata, frames, t, status):
        m = indata.mean(axis=1) if indata.shape[1] > 1 else indata[:, 0]
        chunks.append(m.copy())
        level[0] = float(np.sqrt(np.mean(m ** 2)))

    info = sd.query_devices(device_index, "input")
    ch = max(1, min(2, int(info["max_input_channels"])))
    with sd.InputStream(device=device_index, samplerate=rate, channels=ch, dtype="float32", callback=cb):
        t0 = time.monotonic()
        while (el := time.monotonic() - t0) < seconds:
            if on_tick:
                on_tick(el, level[0])
            time.sleep(0.2)
    return (np.concatenate(chunks) if chunks else np.zeros(0, np.float32)), rate


def play(wav: bytes, device_index: int | None = None) -> None:
    import sounddevice as sd

    with wave.open(io.BytesIO(wav), "rb") as w:
        a = np.frombuffer(w.readframes(w.getnframes()), dtype="<i2").astype(np.float32) / 32768
        sd.play(a, w.getframerate(), device=device_index)
        sd.wait()
