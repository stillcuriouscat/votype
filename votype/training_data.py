"""Training data: one CSV row per Recording, append-only, compatible with transcriptions.csv."""

import csv
from datetime import datetime
from pathlib import Path

CSV_HEADER = ["timestamp", "audio_path", "primary_asr", "secondary_asr", "polished", "post_processor"]


def append_row(csv_path: Path, recording: Path, primary: str, secondary: str,
               polished: str, polishing_model: str) -> None:
    """Append one row; write the header only when the file is new.

    The legacy column name `post_processor` is kept for compatibility; it holds the Polishing model.
    """
    csv_path.parent.mkdir(parents=True, exist_ok=True)
    is_new = not csv_path.exists()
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
        ])
