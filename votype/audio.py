"""Recording preprocessing: trim the recorder's startup clipping burst; detect a dead microphone;
cut a long Recording into pieces at pauses."""

import array
import io
import math
import operator
import wave
from dataclasses import dataclass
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


PIECE_MAX_S = 290.0  # as long as the ASR services take: SenseVoice rejects more than 300 s (--max-audio-seconds)
CUT_SEARCH_S = 30.0  # each cut is the quietest point in the last CUT_SEARCH_S seconds of a piece
QUIET_WINDOW_MS = 300  # loudness is averaged over this window: a pause, not the gap inside a word


@dataclass(frozen=True)
class Piece:
    """One part of a Recording, sent to the ASR services on its own."""

    start_s: float
    end_s: float
    wav_bytes: bytes


def _energy(samples: array.array, start: int, size: int) -> int:
    chunk = samples[start:start + size]
    return sum(map(operator.mul, chunk, chunk))


def _quietest_cut(samples: array.array, first: int, last: int, chunk_size: int) -> int:
    """Sample index in the middle of the quietest QUIET_WINDOW_MS stretch within samples[first:last]."""
    energies = [_energy(samples, start, chunk_size) for start in range(first, last - chunk_size + 1, chunk_size)]
    window = max(1, QUIET_WINDOW_MS // CHUNK_MS)
    if len(energies) <= window:
        return last
    running = sum(energies[:window])
    best_sum, best_start = running, 0
    for i in range(1, len(energies) - window + 1):
        running += energies[i + window - 1] - energies[i - 1]
        if running <= best_sum:
            best_sum, best_start = running, i
    return first + (best_start + window // 2) * chunk_size


def cut(wav_bytes: bytes, max_s: float = PIECE_MAX_S, search_s: float = CUT_SEARCH_S) -> list[Piece]:
    """Cut a Recording into pieces of at most `max_s` seconds, each cut at the quietest point near its end.

    A Recording no longer than `max_s` is one piece holding the original bytes. The pieces cover the
    whole Recording in order, without gaps or overlap. Non-16-bit audio is never cut.
    """
    with wave.open(io.BytesIO(wav_bytes), "rb") as wav:
        params = wav.getparams()
        frames = wav.readframes(params.nframes)
    duration_s = params.nframes / params.framerate
    if duration_s <= max_s or params.sampwidth != 2:
        return [Piece(0.0, duration_s, wav_bytes)]
    samples = array.array("h", frames)
    channels = params.nchannels
    rate = params.framerate * channels  # samples per second, all channels interleaved
    chunk_size = int(CHUNK_MS * params.framerate / 1000) * channels
    max_len = int(max_s * params.framerate) * channels
    search_len = int(search_s * params.framerate) * channels
    pieces, start = [], 0
    while start < len(samples):
        end = len(samples)
        if end - start > max_len:
            end = _quietest_cut(samples, start + max_len - search_len, start + max_len, chunk_size)
        piece = _to_wav_bytes(channels, params.sampwidth, params.framerate, samples[start:end].tobytes())
        pieces.append(Piece(start / rate, end / rate, piece))
        start = end
    return pieces
