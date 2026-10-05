"""Training data: one CSV row per Recording, append-only, compatible with transcriptions.csv."""

import csv
import io
import os
from datetime import datetime
from pathlib import Path

LEGACY_CSV_HEADER = ["timestamp", "audio_path", "primary_asr", "secondary_asr", "polished", "post_processor"]
FAILED_STEP_CSV_HEADER = [*LEGACY_CSV_HEADER, "failed_step"]
CSV_HEADER = [*FAILED_STEP_CSV_HEADER, "polish", "asr_service", "asr_model"]
OLDER_CSV_HEADERS = (LEGACY_CSV_HEADER, FAILED_STEP_CSV_HEADER)  # upgraded in place by appending columns
POLISH_ON = "on"
POLISH_OFF = "off"
POLISH_SHORT = "short"  # Polish on, but a Short Transcript: the primary text typed without Polish


def _header_line(header: list[str]) -> bytes:
    buffer = io.StringIO()
    csv.writer(buffer, lineterminator="").writerow(header)
    return buffer.getvalue().encode("utf-8")


def _upgrade_older_header(csv_path: Path) -> None:
    """Append the missing columns to an older header; data rows are left byte-for-byte as they are.

    Older rows simply have no value for the new last columns. The file is replaced atomically.
    """
    content = csv_path.read_bytes()
    first_line_end = content.find(b"\n")
    first_line = content if first_line_end < 0 else content[:first_line_end]
    if first_line.rstrip(b"\r") not in {_header_line(header) for header in OLDER_CSV_HEADERS}:
        return
    rest = content[len(first_line.rstrip(b"\r")):]
    temp_path = csv_path.with_name(csv_path.name + ".tmp")
    temp_path.write_bytes(_header_line(CSV_HEADER) + rest)
    os.replace(temp_path, csv_path)


def append_row(csv_path: Path, recording: Path, primary: str, secondary: str,
               polished: str, polishing_model: str, failed_step: str = "", polish: str = POLISH_ON,
               asr_service: str = "", asr_model: str = "") -> None:
    """Append one row; write the header only when the file is new.

    The legacy column name `post_processor` is kept for compatibility; it holds the Polishing model
    (empty with Polish off, for a Short Transcript and for silence). `failed_step`
    names the failed steps joined by "+", or is empty when every step succeeded. `polish` is "on",
    "off" or "short" (a Short Transcript, typed without Polish); with Polish off, `asr_service` and
    `asr_model` name the single ASR service (base URL) and model that produced the text.
    """
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    is_new = not csv_path.exists()
    if not is_new:
        _upgrade_older_header(csv_path)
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
            polish,
            asr_service,
            asr_model,
        ])
