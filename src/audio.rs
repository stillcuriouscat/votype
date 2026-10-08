//! Recording preprocessing (votype/audio.py): trim the recorder's startup clipping burst; detect a dead microphone;
//! cut a long Recording into pieces at pauses.

use crate::error::Error;
use crate::py::OsError;
use crate::wave;

const CLIPPING_RMS_THRESHOLD: f64 = 30000.0;
const CHUNK_MS: u64 = 10;
const MIN_CLEAN_MS: u64 = 30;
/// As long as the ASR services take: SenseVoice rejects more than 300 s (--max-audio-seconds).
pub const PIECE_MAX_S: f64 = 290.0;
/// Each cut is the quietest point in the last CUT_SEARCH_S seconds of a piece.
const CUT_SEARCH_S: f64 = 30.0;
/// Loudness is averaged over this window: a pause, not the gap inside a word.
const QUIET_WINDOW_MS: u64 = 300;

/// array.array("h", frames).
fn samples_of(frames: &[u8]) -> Result<Vec<i16>, Error> {
    if frames.len() % 2 != 0 {
        return Err(Error::value("bytes length not a multiple of item size"));
    }
    Ok(frames.chunks_exact(2).map(|pair| i16::from_le_bytes([pair[0], pair[1]])).collect())
}

fn sum_of_squares(samples: &[i16]) -> u128 {
    samples.iter().map(|&s| (s as i64 * s as i64) as u128).sum()
}

/// math.sqrt(sum(s * s for s in samples) / len(samples)). Exact while the sum stays below 2**53 (chunks of up to
/// 8 million samples), as Python's int / int is.
fn rms(samples: &[i16]) -> f64 {
    (sum_of_squares(samples) as f64 / samples.len() as f64).sqrt()
}

/// int(CHUNK_MS * framerate / 1000) * nchannels: the samples of one 10 ms chunk, all channels.
fn chunk_size(params: &wave::Params) -> usize {
    (CHUNK_MS * params.framerate as u64 / 1000) as usize * params.nchannels as usize
}

/// Index of the first chunk after the leading clipping, or None if nothing to trim.
fn clipping_end_chunk(samples: &[i16], chunk_size: usize) -> Option<usize> {
    let total_chunks = samples.len() / chunk_size;
    if total_chunks == 0 || rms(&samples[..chunk_size]) < CLIPPING_RMS_THRESHOLD {
        return None;
    }
    let min_clean_chunks = (MIN_CLEAN_MS / CHUNK_MS).max(1) as usize;
    let mut consecutive_clean = 0;
    for i in 0..total_chunks {
        if rms(&samples[i * chunk_size..(i + 1) * chunk_size]) < CLIPPING_RMS_THRESHOLD {
            consecutive_clean += 1;
            if consecutive_clean >= min_clean_chunks {
                return Some(i + 1 - min_clean_chunks);
            }
        } else {
            consecutive_clean = 0;
        }
    }
    None // entirely clipping: keep the Recording as it is
}

fn samples_bytes(samples: &[i16]) -> Vec<u8> {
    samples.iter().flat_map(|s| s.to_le_bytes()).collect()
}

/// The Recording's WAV bytes with any leading clipping burst removed. The file itself is never modified;
/// non-16-bit audio is returned unchanged.
pub fn trim_leading_clipping(recording: &str) -> Result<Vec<u8>, Error> {
    let original = std::fs::read(recording).map_err(|err| Error::Os(OsError::from_io(&err, Some(recording))))?;
    let wav = wave::read(&original)?;
    if wav.params.sampwidth != 2 {
        return Ok(original);
    }
    let samples = samples_of(&wav.frames)?;
    let chunk_size = chunk_size(&wav.params);
    let clip_end = if chunk_size > 0 { clipping_end_chunk(&samples, chunk_size) } else { None };
    let Some(clip_end) = clip_end else { return Ok(original) };
    let trimmed = &samples[(clip_end * chunk_size).min(samples.len())..];
    let p = wav.params;
    wave::write(p.nchannels, p.sampwidth, p.framerate, &samples_bytes(trimmed))
}

/// True if every sample is exactly zero: the microphone delivered no signal at all.
///
/// A quiet room is never exactly zero (its noise floor has an RMS of 10 or more), but a switched-off wireless
/// microphone whose receiver is still plugged in records pure digital zero.
pub fn is_digital_silence(wav_bytes: &[u8]) -> Result<bool, Error> {
    Ok(wave::read(wav_bytes)?.frames.iter().all(|&b| b == 0))
}

/// One part of a Recording, sent to the ASR services on its own.
pub struct Piece {
    pub start_s: f64,
    pub end_s: f64,
    pub wav_bytes: Vec<u8>,
}

fn energy(samples: &[i16], start: usize, size: usize) -> u128 {
    sum_of_squares(&samples[start.min(samples.len())..(start + size).min(samples.len())])
}

/// Sample index in the middle of the quietest QUIET_WINDOW_MS stretch within samples[first..last].
fn quietest_cut(samples: &[i16], first: usize, last: usize, chunk_size: usize) -> Result<usize, Error> {
    if chunk_size == 0 {
        return Err(Error::value("range() arg 3 must not be zero"));
    }
    let mut energies = Vec::new();
    let mut start = first;
    while start + chunk_size < last + 1 {
        energies.push(energy(samples, start, chunk_size));
        start += chunk_size;
    }
    let window = (QUIET_WINDOW_MS / CHUNK_MS).max(1) as usize;
    if energies.len() <= window {
        return Ok(last);
    }
    let mut running: i128 = energies[..window].iter().map(|&e| e as i128).sum();
    let (mut best_sum, mut best_start) = (running, 0);
    for i in 1..energies.len() - window + 1 {
        running += energies[i + window - 1] as i128 - energies[i - 1] as i128;
        if running <= best_sum {
            (best_sum, best_start) = (running, i);
        }
    }
    Ok(first + (best_start + window / 2) * chunk_size)
}

/// int(seconds * framerate) * channels.
fn samples_in(seconds: f64, params: &wave::Params) -> usize {
    (seconds * params.framerate as f64) as usize * params.nchannels as usize
}

/// Cut a Recording into pieces of at most PIECE_MAX_S seconds, each cut at the quietest point near its end.
///
/// A Recording no longer than that is one piece holding the original bytes. The pieces cover the whole Recording
/// in order, without gaps or overlap. Non-16-bit audio is never cut.
pub fn cut(wav_bytes: &[u8]) -> Result<Vec<Piece>, Error> {
    let wav = wave::read(wav_bytes)?;
    let p = wav.params;
    if p.framerate == 0 {
        return Err(Error::unexpected("ZeroDivisionError", "division by zero"));
    }
    let duration_s = p.nframes as f64 / p.framerate as f64;
    if duration_s <= PIECE_MAX_S || p.sampwidth != 2 {
        return Ok(vec![Piece { start_s: 0.0, end_s: duration_s, wav_bytes: wav_bytes.to_vec() }]);
    }
    let samples = samples_of(&wav.frames)?;
    let rate = p.framerate as f64 * p.nchannels as f64; // samples per second, all channels interleaved
    let chunk_size = chunk_size(&p);
    let max_len = samples_in(PIECE_MAX_S, &p);
    let search_len = samples_in(CUT_SEARCH_S, &p);
    let mut pieces = Vec::new();
    let mut start = 0;
    while start < samples.len() {
        let mut end = samples.len();
        if end - start > max_len {
            end = quietest_cut(&samples, start + max_len - search_len, start + max_len, chunk_size)?;
        }
        let piece = wave::write(p.nchannels, p.sampwidth, p.framerate, &samples_bytes(&samples[start..end]))?;
        pieces.push(Piece { start_s: start as f64 / rate, end_s: end as f64 / rate, wav_bytes: piece });
        start = end;
    }
    Ok(pieces)
}
