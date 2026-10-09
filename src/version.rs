//! The version of this votype (`__version__` of votype/__init__.py).
//!
//! It is built in from votype/__init__.py (build.rs), into a slot of the binary that scripts/build-deb.sh
//! stamps with the package version, as it stamps votype/__init__.py of the Python package. The slot is
//! SLOT_MARKER followed by the version, padded with NUL bytes to SLOT_VERSION_LEN; build-deb.sh finds it by
//! the marker, which is in the binary exactly once (only the static below holds it).

use std::sync::OnceLock;

const SLOT_MARKER: &[u8] = b"votype-version-slot:";
const MARKER_LEN: usize = SLOT_MARKER.len();
const SLOT_VERSION_LEN: usize = 64; // scripts/build-deb.sh: RUST_VERSION_SLOT_LEN
const SLOT_LEN: usize = MARKER_LEN + SLOT_VERSION_LEN;

static SLOT: [u8; SLOT_LEN] = slot(env!("VOTYPE_VERSION").as_bytes());

const fn slot(version: &[u8]) -> [u8; SLOT_LEN] {
    assert!(version.len() <= SLOT_VERSION_LEN, "the version does not fit the version slot");
    let mut slot = [0u8; SLOT_LEN];
    let mut i = 0;
    while i < MARKER_LEN {
        slot[i] = SLOT_MARKER[i];
        i += 1;
    }
    let mut j = 0;
    while j < version.len() {
        slot[MARKER_LEN + j] = version[j];
        j += 1;
    }
    slot
}

/// The version in the slot: the built-in one, or the one build-deb.sh stamped over it.
pub fn current() -> &'static str {
    static VERSION: OnceLock<String> = OnceLock::new();
    VERSION.get_or_init(|| {
        // Volatile: the compiler must read the bytes in the binary, not use the value it built in.
        let slot = unsafe { std::ptr::read_volatile(&SLOT) };
        let stamped = &slot[MARKER_LEN..];
        let end = stamped.iter().position(|&byte| byte == 0).unwrap_or(stamped.len());
        String::from_utf8_lossy(&stamped[..end]).into_owned()
    })
}
