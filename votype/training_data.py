"""Training data: one CSV row per Recording, append-only, compatible with transcriptions.csv."""

import csv
import io
import os
from datetime import datetime
from pathlib import Path

LEGACY_CSV_HEADER = ["timestamp", "audio_path", "primary_asr", "secondary_asr", "polished", "post_processor"]
CSV_HEADER = [*LEGACY_CSV_HEADER, "failed_step"]


def _header_line(header: list[str]) -> bytes:
    buffer = io.StringIO()
    csv.writer(buffer, lineterminator="").writerow(header)
    return buffer.getvalue().encode("utf-8")


def _upgrade_legacy_header(csv_path: Path) -> None:
    """Append the `failed_step` column to a legacy header; data rows are left byte-for-byte as they are.

    Legacy rows simply have no value for the new last column. The file is replaced atomically.
    """
    content = csv_path.read_bytes()
    first_line_end = content.find(b"\n")
    first_line = content if first_line_end < 0 else content[:first_line_end]
    if first_line.rstrip(b"\r") != _header_line(LEGACY_CSV_HEADER):
        return
    rest = content[len(first_line.rstrip(b"\r")):]
    temp_path = csv_path.with_name(csv_path.name + ".tmp")
    temp_path.write_bytes(_header_line(CSV_HEADER) + rest)
    os.replace(temp_path, csv_path)


def append_row(csv_path: Path, recording: Path, primary: str, secondary: str,
               polished: str, polishing_model: str, failed_step: str = "") -> None:
    """Append one row; write the header only when the file is new.

    The legacy column name `post_processor` is kept for compatibility; it holds the Polishing model.
    `failed_step` names the failed steps joined by "+", or is empty when every step succeeded.
    """
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    is_new = not csv_path.exists()
    if not is_new:
        _upgrade_legacy_header(csv_path)
    with open(csv_path, "a", newline="", encoding="utf-8") as f:
        writer = csv.writer(f)
        if is_new:
            writer.writerow(CSV_HEADER)
        writer.writerow([
            datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            str(recording),
            primary,
            secondary,
            polished,
            polishing_model,
            failed_step,
        ])
