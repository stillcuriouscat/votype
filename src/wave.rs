//! WAV files as Python 3.12's wave module reads and writes them: the same chunk walk (the RIFF size limits every
//! read, odd chunks are padded), the same header values, and the same failures (wave.Error texts; EOFError and
//! RuntimeError where Python's reader raises them), so a Recording is read, cut and sent exactly as before.

use crate::error::Error;

const WAVE_FORMAT_PCM: u16 = 0x0001;
const WAVE_FORMAT_EXTENSIBLE: u16 = 0xFFFE;
const KSDATAFORMAT_SUBTYPE_PCM: &[u8; 16] = b"\x01\x00\x00\x00\x00\x00\x10\x00\x80\x00\x00\xaa\x00\x38\x9b\x71";

/// What wave.Wave_read.getparams() reports.
#[derive(Debug, Clone, Copy)]
pub struct Params {
    pub nchannels: u32,
    pub sampwidth: u32,
    pub framerate: u32,
    /// From the data chunk's size field (data chunk size // frame size), even when the file is shorter.
    pub nframes: u64,
}

/// An opened WAV: its parameters and the bytes readframes(nframes) returns.
pub struct Wav {
    pub params: Params,
    /// readframes(params.nframes): the data chunk's whole frames, as far as the file (and its RIFF size) holds them.
    pub frames: Vec<u8>,
}

fn wave_error(message: impl Into<String>) -> Error {
    Error::unexpected("wave.Error", message)
}

fn eof() -> Error {
    Error::unexpected("EOFError", "")
}

/// The open file: reads return what is left, a seek may go past the end.
struct File<'a> {
    bytes: &'a [u8],
    pos: usize,
}

impl File<'_> {
    fn read(&mut self, n: u64) -> &[u8] {
        let start = self.pos.min(self.bytes.len());
        let end = start + (n.min((self.bytes.len() - start) as u64) as usize);
        self.pos = self.pos.max(end);
        &self.bytes[start..end]
    }
}

/// wave._Chunk over the file (the RIFF chunk) or over the RIFF chunk (the chunks inside it).
struct Chunk {
    size: u64,
    size_read: u64,
}

/// The RIFF chunk: every read of an inner chunk goes through it.
struct Riff<'a> {
    file: File<'a>,
    chunk: Chunk,
    offset: usize,
}

impl Riff<'_> {
    fn read(&mut self, n: u64) -> Vec<u8> {
        let chunk = &mut self.chunk;
        if chunk.size_read >= chunk.size {
            return Vec::new();
        }
        let n = n.min(chunk.size - chunk.size_read);
        let data = self.file.read(n).to_vec();
        chunk.size_read += data.len() as u64;
        if chunk.size_read == chunk.size && chunk.size & 1 == 1 {
            chunk.size_read += self.file.read(1).len() as u64;
        }
        data
    }

    /// seek(n, 1): Python raises RuntimeError past the end of the RIFF chunk.
    fn skip(&mut self, n: u64) -> Result<(), Error> {
        let pos = n + self.chunk.size_read;
        if pos > self.chunk.size {
            return Err(Error::unexpected("RuntimeError", ""));
        }
        self.file.pos = self.offset + pos as usize;
        self.chunk.size_read = pos;
        Ok(())
    }

    /// _Chunk(riff): the next chunk's name and size; None at the end (EOFError, which ends the walk).
    fn next_chunk(&mut self) -> Option<([u8; 4], Chunk)> {
        let name = self.read(4);
        let name: [u8; 4] = name.try_into().ok()?;
        let size: [u8; 4] = self.read(4).try_into().ok()?;
        Some((name, Chunk { size: u32::from_le_bytes(size) as u64, size_read: 0 }))
    }

    fn read_in(&mut self, chunk: &mut Chunk, n: u64) -> Vec<u8> {
        if chunk.size_read >= chunk.size {
            return Vec::new();
        }
        let n = n.min(chunk.size - chunk.size_read);
        let data = self.read(n);
        chunk.size_read += data.len() as u64;
        if chunk.size_read == chunk.size && chunk.size & 1 == 1 {
            chunk.size_read += self.read(1).len() as u64;
        }
        data
    }

    fn skip_rest(&mut self, chunk: &mut Chunk) -> Result<(), Error> {
        let mut n = chunk.size - chunk.size_read;
        if chunk.size & 1 == 1 {
            n += 1;
        }
        self.skip(n)?;
        chunk.size_read += n;
        Ok(())
    }
}

fn u16_at(bytes: &[u8], at: usize) -> u16 {
    u16::from_le_bytes([bytes[at], bytes[at + 1]])
}

fn u32_at(bytes: &[u8], at: usize) -> u32 {
    u32::from_le_bytes([bytes[at], bytes[at + 1], bytes[at + 2], bytes[at + 3]])
}

/// str(uuid.UUID(bytes_le=sub_format)).
fn uuid_bytes_le(b: &[u8]) -> String {
    let order = [3, 2, 1, 0, 5, 4, 7, 6, 8, 9, 10, 11, 12, 13, 14, 15];
    let hex: String = order.iter().map(|&i| format!("{:02x}", b[i])).collect();
    format!("{}-{}-{}-{}-{}", &hex[0..8], &hex[8..12], &hex[12..16], &hex[16..20], &hex[20..32])
}

/// Wave_read._read_fmt_chunk: (nchannels, sampwidth, framerate).
fn read_fmt(riff: &mut Riff, chunk: &mut Chunk) -> Result<(u32, u32, u32), Error> {
    let head = riff.read_in(chunk, 14);
    if head.len() < 14 {
        return Err(eof());
    }
    let (format, nchannels, framerate) = (u16_at(&head, 0), u16_at(&head, 2) as u32, u32_at(&head, 4));
    if format != WAVE_FORMAT_PCM && format != WAVE_FORMAT_EXTENSIBLE {
        return Err(wave_error(format!("unknown format: {format}")));
    }
    let bits = riff.read_in(chunk, 2);
    if bits.len() < 2 {
        return Err(eof());
    }
    let bits = u16_at(&bits, 0) as u32;
    if format == WAVE_FORMAT_EXTENSIBLE {
        if riff.read_in(chunk, 8).len() < 8 {
            return Err(eof());
        }
        let sub_format = riff.read_in(chunk, 16);
        if sub_format.len() < 16 {
            return Err(eof());
        }
        if sub_format.as_slice() != KSDATAFORMAT_SUBTYPE_PCM {
            return Err(wave_error(format!("unknown extended format: {}", uuid_bytes_le(&sub_format))));
        }
    }
    let sampwidth = bits.div_ceil(8);
    if sampwidth == 0 {
        return Err(wave_error("bad sample width"));
    }
    if nchannels == 0 {
        return Err(wave_error("bad # of channels"));
    }
    Ok((nchannels, sampwidth, framerate))
}

/// wave.open(file).getparams() and readframes(getnframes()).
pub fn read(bytes: &[u8]) -> Result<Wav, Error> {
    open(bytes, true)
}

/// wave.open(file).getparams() alone.
pub fn params(bytes: &[u8]) -> Result<Params, Error> {
    Ok(open(bytes, false)?.params)
}

fn open(bytes: &[u8], with_frames: bool) -> Result<Wav, Error> {
    let mut file = File { bytes, pos: 0 };
    let name = file.read(4).to_vec();
    if name.len() < 4 {
        return Err(eof());
    }
    let size: [u8; 4] = file.read(4).try_into().map_err(|_| eof())?;
    let mut riff = Riff { offset: file.pos, file, chunk: Chunk { size: u32::from_le_bytes(size) as u64, size_read: 0 } };
    if name != b"RIFF" {
        return Err(wave_error("file does not start with RIFF id"));
    }
    if riff.read(4) != b"WAVE" {
        return Err(wave_error("not a WAVE file"));
    }
    let mut fmt = None;
    while let Some((name, mut chunk)) = riff.next_chunk() {
        match &name {
            b"fmt " => fmt = Some(read_fmt(&mut riff, &mut chunk)?),
            b"data" => {
                let Some((nchannels, sampwidth, framerate)) = fmt else {
                    return Err(wave_error("data chunk before fmt chunk"));
                };
                let framesize = (nchannels * sampwidth) as u64;
                let nframes = chunk.size / framesize;
                let frames = if nframes == 0 || !with_frames {
                    Vec::new()
                } else {
                    riff.read_in(&mut chunk, nframes * framesize)
                };
                return Ok(Wav { params: Params { nchannels, sampwidth, framerate, nframes }, frames });
            }
            _ => {}
        }
        riff.skip_rest(&mut chunk)?;
    }
    Err(wave_error("fmt chunk and/or data chunk missing"))
}

fn struct_u32(value: u64) -> Result<[u8; 4], Error> {
    u32::try_from(value)
        .map(u32::to_le_bytes)
        .map_err(|_| Error::unexpected("struct.error", "'L' format requires 0 <= number <= 4294967295"))
}

/// The bytes wave.open(BytesIO(), "wb") produces for these parameters and frames (setnchannels, setsampwidth,
/// setframerate, writeframes, close): a 44-byte PCM header whose sizes are those of `frames`.
pub fn write(nchannels: u32, sampwidth: u32, framerate: u32, frames: &[u8]) -> Result<Vec<u8>, Error> {
    let mut out = Vec::with_capacity(44 + frames.len());
    out.extend_from_slice(b"RIFF");
    out.extend_from_slice(&struct_u32(36 + frames.len() as u64)?);
    out.extend_from_slice(b"WAVEfmt ");
    out.extend_from_slice(&16u32.to_le_bytes());
    out.extend_from_slice(&WAVE_FORMAT_PCM.to_le_bytes());
    out.extend_from_slice(&(nchannels as u16).to_le_bytes());
    out.extend_from_slice(&framerate.to_le_bytes());
    out.extend_from_slice(&struct_u32(nchannels as u64 * framerate as u64 * sampwidth as u64)?);
    let block_align = u16::try_from(nchannels * sampwidth)
        .map_err(|_| Error::unexpected("struct.error", "'H' format requires 0 <= number <= 65535"))?;
    out.extend_from_slice(&block_align.to_le_bytes());
    out.extend_from_slice(&((sampwidth * 8) as u16).to_le_bytes());
    out.extend_from_slice(b"data");
    out.extend_from_slice(&struct_u32(frames.len() as u64)?);
    out.extend_from_slice(frames);
    Ok(out)
}
