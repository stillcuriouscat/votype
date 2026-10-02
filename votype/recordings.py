"""Recording files: naming and retention.

Recordings are Training data, kept flat in the config root as
recording_YYYYMMDD_HHMMSS.wav until their total size exceeds a cap.
"""

import logging
from datetime import datetime
from pathlib import Path

RECORDING_GLOB = "recording_*.wav"

log = logging.getLogger(__name__)


def new_recording_path(root: Path) -> Path:
    """A fresh timestamped path under root; never an existing file."""
    stem = f"recording_{datetime.now().strftime('%Y%m%d_%H%M%S')}"
    path = root / f"{stem}.wav"
    suffix = 1
    while path.exists():
        path = root / f"{stem}_{suffix}.wav"
        suffix += 1
    return path


def enforce_retention(root: Path, max_total_bytes: int) -> None:
    """Keep every Recording until their total exceeds max_total_bytes, then delete the oldest first."""
    files = []
    for path in root.glob(RECORDING_GLOB):
        try:
            stat = path.stat()
        except OSError:
            continue
        files.append((stat.st_mtime, stat.st_size, path))
    total = sum(size for _, size, _ in files)
    for _, size, path in sorted(files):
        if total <= max_total_bytes:
            break
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            log.warning("could not delete old Recording %s: %s", path, exc)
            continue
        total -= size
        log.info("deleted oldest Recording (total over cap): %s", path.name)
