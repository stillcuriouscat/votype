"""Traditional -> Simplified Chinese conversion through the system OpenCC library.

Ubuntu ships libopencc (apt: libopencc1.1, libopencc-data) but no Python binding, so this
calls its C API through ctypes. The library is opened on first use; when it is missing,
`to_simplified` raises ConversionUnavailable and the caller decides what to do.
"""

import ctypes
import threading

LIBRARY_NAMES = ("libopencc.so.1.1", "libopencc.so")
CONFIG = b"t2s.json"  # Traditional -> Simplified, characters and phrases (no regional vocabulary)
_OPEN_FAILED = ctypes.c_void_p(-1).value


class ConversionUnavailable(Exception):
    """The OpenCC library or its t2s data is not installed."""


class _OpenCC:
    def __init__(self) -> None:
        self._lib = self._load()
        self._lib.opencc_open.restype = ctypes.c_void_p
        self._lib.opencc_open.argtypes = [ctypes.c_char_p]
        self._lib.opencc_convert_utf8.restype = ctypes.c_void_p
        self._lib.opencc_convert_utf8.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_size_t]
        self._lib.opencc_convert_utf8_free.argtypes = [ctypes.c_void_p]
        self._handle = self._lib.opencc_open(CONFIG)
        if self._handle in (None, _OPEN_FAILED):
            raise ConversionUnavailable(f"OpenCC cannot open {CONFIG.decode()} (is libopencc-data installed?)")
        self._lock = threading.Lock()  # one converter instance is not documented as thread-safe

    @staticmethod
    def _load() -> ctypes.CDLL:
        errors = []
        for name in LIBRARY_NAMES:
            try:
                return ctypes.CDLL(name)
            except OSError as exc:
                errors.append(str(exc))
        raise ConversionUnavailable(f"OpenCC library not found ({'; '.join(errors)}); "
                                    f"install it with: sudo apt install libopencc1.1 libopencc-data")

    def convert(self, text: str) -> str:
        data = text.encode("utf-8")
        with self._lock:
            result = self._lib.opencc_convert_utf8(self._handle, data, len(data))
            if not result:
                raise ConversionUnavailable("OpenCC conversion failed")
            try:
                return ctypes.string_at(result).decode("utf-8")
            finally:
                self._lib.opencc_convert_utf8_free(result)


_converter: _OpenCC | None = None
_init_lock = threading.Lock()


def _get_converter() -> _OpenCC:
    global _converter
    with _init_lock:
        if _converter is None:
            _converter = _OpenCC()
        return _converter


def available() -> bool:
    try:
        _get_converter()
    except ConversionUnavailable:
        return False
    return True


def to_simplified(text: str) -> str:
    """Convert Traditional Chinese to Simplified; other text passes through unchanged."""
    return _get_converter().convert(text)
