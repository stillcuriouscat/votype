//! Traditional -> Simplified Chinese conversion through the system OpenCC library (votype/chinese.py).
//!
//! The library (apt: libopencc1.1, libopencc-data) is opened with dlopen on first use, as Python's ctypes opens
//! it, so the conversion is the system library's byte for byte. When it is missing, `to_simplified` fails with
//! ConvertError::Unavailable and the caller decides what to do.

use std::ffi::{CStr, CString, c_char, c_void};
use std::sync::Mutex;

use crate::error::Error;

const LIBRARY_NAMES: [&str; 2] = ["libopencc.so.1.1", "libopencc.so"];
/// Traditional -> Simplified, characters and phrases (no regional vocabulary).
const CONFIG: &str = "t2s.json";

type OpenFn = unsafe extern "C" fn(*const c_char) -> *mut c_void;
type ConvertFn = unsafe extern "C" fn(*mut c_void, *const c_char, usize) -> *mut c_char;
type FreeFn = unsafe extern "C" fn(*mut c_char);

/// The open converter; the handle is used under the lock only (OpenCC does not document thread safety).
struct OpenCc {
    handle: *mut c_void,
    convert: ConvertFn,
    free: FreeFn,
}

// SAFETY: the handle is only touched through CONVERTER's mutex.
unsafe impl Send for OpenCc {}

/// Why a conversion did not happen.
#[derive(Debug, Clone)]
pub enum ConvertError {
    /// The OpenCC library or its t2s data is not installed: the text of Python's ConversionUnavailable.
    Unavailable(String),
    /// What Python does not catch here (a library without the C API, output that is not UTF-8).
    Other(Error),
}

static CONVERTER: Mutex<Option<OpenCc>> = Mutex::new(None);

/// The dlerror() text (empty when there is none).
pub fn dlerror() -> String {
    // SAFETY: dlerror returns NULL or a NUL-terminated message owned by libc.
    let message = unsafe { libc::dlerror() };
    if message.is_null() {
        return String::new();
    }
    // SAFETY: non-null, NUL-terminated (above).
    unsafe { CStr::from_ptr(message) }.to_string_lossy().into_owned()
}

/// ctypes.CDLL(name): dlopen(name, RTLD_NOW | RTLD_LOCAL); the dlerror() text when it fails.
fn load() -> Result<*mut c_void, ConvertError> {
    let mut errors = Vec::new();
    for name in LIBRARY_NAMES {
        let c_name = CString::new(name).expect("no NUL");
        // SAFETY: a valid NUL-terminated name.
        let library = unsafe { libc::dlopen(c_name.as_ptr(), libc::RTLD_NOW | libc::RTLD_LOCAL) };
        if !library.is_null() {
            return Ok(library);
        }
        errors.push(dlerror());
    }
    Err(ConvertError::Unavailable(format!(
        "OpenCC library not found ({}); install it with: sudo apt install libopencc1.1 libopencc-data",
        errors.join("; ")
    )))
}

/// The symbol; ctypes raises AttributeError when the library lacks it.
fn symbol(library: *mut c_void, name: &str) -> Result<*mut c_void, ConvertError> {
    let c_name = CString::new(name).expect("no NUL");
    // SAFETY: a handle from dlopen and a valid NUL-terminated name.
    let address = unsafe { libc::dlsym(library, c_name.as_ptr()) };
    if address.is_null() {
        return Err(ConvertError::Other(Error::unexpected("AttributeError", dlerror())));
    }
    Ok(address)
}

fn open() -> Result<OpenCc, ConvertError> {
    let library = load()?;
    // SAFETY: the symbols are OpenCC's C API functions with these signatures (opencc.h).
    let (open, convert, free) = unsafe {
        (
            std::mem::transmute::<*mut c_void, OpenFn>(symbol(library, "opencc_open")?),
            std::mem::transmute::<*mut c_void, ConvertFn>(symbol(library, "opencc_convert_utf8")?),
            std::mem::transmute::<*mut c_void, FreeFn>(symbol(library, "opencc_convert_utf8_free")?),
        )
    };
    let config = CString::new(CONFIG).expect("no NUL");
    // SAFETY: a valid NUL-terminated config name.
    let handle = unsafe { open(config.as_ptr()) };
    if handle.is_null() || handle as isize == -1 {
        return Err(ConvertError::Unavailable(format!("OpenCC cannot open {CONFIG} (is libopencc-data installed?)")));
    }
    Ok(OpenCc { handle, convert, free })
}

/// Convert Traditional Chinese to Simplified; other text passes through unchanged.
pub fn to_simplified(text: &str) -> Result<String, ConvertError> {
    let mut converter = CONVERTER.lock().unwrap_or_else(|poisoned| poisoned.into_inner());
    if converter.is_none() {
        *converter = Some(open()?);
    }
    let cc = converter.as_ref().expect("opened above");
    // ctypes passes the bytes object's buffer, which ends in a NUL after its length.
    let mut data = text.as_bytes().to_vec();
    let length = data.len();
    data.push(0);
    // SAFETY: an open handle, a buffer of `length` bytes (NUL-terminated after them).
    let result = unsafe { (cc.convert)(cc.handle, data.as_ptr().cast(), length) };
    if result.is_null() {
        return Err(ConvertError::Unavailable("OpenCC conversion failed".to_string()));
    }
    // SAFETY: OpenCC returns a NUL-terminated string that it allocated; it is freed once, below.
    let converted = unsafe { CStr::from_ptr(result) }.to_bytes().to_vec();
    // SAFETY: the pointer opencc_convert_utf8 returned, freed with its own free function.
    unsafe { (cc.free)(result) };
    String::from_utf8(converted)
        .map_err(|err| ConvertError::Other(Error::value(crate::py::utf8_error_text(err.as_bytes(), &err.utf8_error()))))
}
