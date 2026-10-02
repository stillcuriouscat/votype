"""Recording preprocessing: trim the recorder's startup clipping burst; detect a dead microphone."""

import array
import io
import math
import wave
from pathlib import Path

CLIPPING_RMS_THRESHOLD = 30000
CHUNK_MS = 10
MIN_CLEAN_MS = 30


def _rms(samples: array.array) -> float:
    return math.sqrt(sum(s * s for s in samples) / len(samples))


def _clipping_end_chunk(samples: array.array, chunk_size: int) -> int | None:
    """Index of the first chunk after the leading clipping, or None if nothing to trim."""
    total_chunks = len(samples) // chunk_size
    if total_chunks == 0 or _rms(samples[:chunk_size]) < CLIPPING_RMS_THRESHOLD:
        return None
    min_clean_chunks = max(1, MIN_CLEAN_MS // CHUNK_MS)
    consecutive_clean = 0
    for i in range(total_chunks):
        if _rms(samples[i * chunk_size:(i + 1) * chunk_size]) < CLIPPING_RMS_THRESHOLD:
            consecutive_clean += 1
            if consecutive_clean >= min_clean_chunks:
                return i - min_clean_chunks + 1
        else:
            consecutive_clean = 0
    return None  # entirely clipping: keep the Recording as it is


def trim_leading_clipping(recording: Path) -> bytes:
    """Return the Recording's WAV bytes with any leading clipping burst removed.

    The Recording file itself is never modified. Non-16-bit audio is returned unchanged.
    """
    original = recording.read_bytes()
    with wave.open(str(recording), "rb") as wav:
        params = wav.getparams()
        frames = wav.readframes(params.nframes)
    if params.sampwidth != 2:
        return original
    samples = array.array("h", frames)
    chunk_size = int(CHUNK_MS * params.framerate / 1000) * params.nchannels
    clip_end = _clipping_end_chunk(samples, chunk_size) if chunk_size else None
    if clip_end is None:
        return original
    trimmed = samples[clip_end * chunk_size:]
    return _to_wav_bytes(params.nchannels, params.sampwidth, params.framerate, trimmed.tobytes())


def _to_wav_bytes(nchannels: int, sampwidth: int, framerate: int, frames: bytes) -> bytes:
    buffer = io.BytesIO()
    with wave.open(buffer, "wb") as out:
        out.setnchannels(nchannels)
        out.setsampwidth(sampwidth)
        out.setframerate(framerate)
        out.writeframes(frames)
    return buffer.getvalue()


def is_digital_silence(wav_bytes: bytes) -> bool:
    """True if every sample is exactly zero: the microphone delivered no signal at all.

    A quiet room is never exactly zero (its noise floor has an RMS of 10 or more), but a switched-off
    wireless microphone whose receiver is still plugged in records pure digital zero.
    """
    with wave.open(io.BytesIO(wav_bytes), "rb") as wav:
        frames = wav.readframes(wav.getnframes())
    return not frames.strip(b"\0")
