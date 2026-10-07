"""Traditional -> Simplified Chinese on the test side: the system OpenCC library (t2s.json) through ctypes.

The .deb depends on libopencc1.1 and libopencc-data, so the host and the sandbox have them. Tests use this
instead of importing votype's own converter. Standard library only.
"""

import ctypes
import threading

LIBRARY = "libopencc.so.1.1"
CONFIG = b"t2s.json"
_OPEN_FAILED = ctypes.c_void_p(-1).value
_lock = threading.Lock()
_converter: tuple[ctypes.CDLL, int] | None = None


def _open() -> tuple[ctypes.CDLL, int]:
    global _converter
    if _converter is None:
        lib = ctypes.CDLL(LIBRARY)
        lib.opencc_open.restype = ctypes.c_void_p
        lib.opencc_open.argtypes = [ctypes.c_char_p]
        lib.opencc_convert_utf8.restype = ctypes.c_void_p
        lib.opencc_convert_utf8.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_size_t]
        lib.opencc_convert_utf8_free.argtypes = [ctypes.c_void_p]
        handle = lib.opencc_open(CONFIG)
        if handle in (None, _OPEN_FAILED):
            raise RuntimeError(f"OpenCC cannot open {CONFIG.decode()} (is libopencc-data installed?)")
        _converter = (lib, handle)
    return _converter


def to_simplified(text: str) -> str:
    """TEXT with Traditional Chinese characters and phrases made Simplified; everything else unchanged."""
    data = text.encode("utf-8")
    with _lock:
        lib, handle = _open()
        result = lib.opencc_convert_utf8(handle, data, len(data))
        if not result:
            raise RuntimeError("OpenCC conversion failed")
        try:
            return ctypes.string_at(result).decode("utf-8")
        finally:
            lib.opencc_convert_utf8_free(result)
