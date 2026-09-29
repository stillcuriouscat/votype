"""L2 Virtual E2E: CSV training data logging.

Tests _log_csv() file I/O without daemon, hardware, or network:
  - Creates CSV with header on first write
  - Appends rows (never overwrites)
  - All 6 fields present: timestamp, audio_path, primary_asr, secondary_asr, polished, post_processor
  - Empty text skipped
  - secondary_asr can be empty (no secondary model)
  - When PP=none, polished == primary_asr

No daemon, no audio, no Kitty, no SSH required.

Usage:
    pytest tests/test_e2e_csv_logging.py -v

E2E features verified:
    - virtual-csv-dual-asr-all-fields
    - virtual-csv-no-secondary
    - virtual-csv-pp-none
    - virtual-csv-appends-not-overwrites
    - virtual-csv-empty-text-no-row
    - virtual-csv-creates-file-and-header
"""

import csv
import json
import sys
import time
from pathlib import Path

import pytest

# Add project root to path
sys.path.insert(0, str(Path(__file__).parent.parent))

E2E_FEATURES = Path(__file__).parent / "e2e_features.json"

EXPECTED_HEADER = ["timestamp", "audio_path", "primary_asr", "secondary_asr", "polished", "post_processor"]


def update_feature(feature_id, passes, error=None):
    """Update a feature's status in e2e_features.json."""
    if not E2E_FEATURES.exists():
        return
    try:
        data = json.loads(E2E_FEATURES.read_text())
        for f in data["features"]:
            if f["id"] == feature_id:
                f["passes"] = passes
                f["last_error"] = error
                break
        data["last_run"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        E2E_FEATURES.write_text(json.dumps(data, indent=2) + "\n")
    except (json.JSONDecodeError, KeyError, OSError):
        pass


# ===========================================================================
# CSV logging tests
# ===========================================================================


class TestCSVCreation:
    """Verify CSV file creation and header."""

    def test_creates_file_and_header(self, tmp_path):
        """First log_csv call creates file with header + data row."""
        feature_id = "virtual-csv-creates-file-and-header"
        csv_path = tmp_path / "transcriptions.csv"
        try:
            from voice_input import _log_csv

            _log_csv(
                csv_path=csv_path,
                audio_path="/tmp/test.wav",
                primary_asr="hello world",
                secondary_asr="",
                polished="Hello world.",
                post_processor="gemini-merge",
            )

            assert csv_path.exists(), "CSV file was not created"

            with open(csv_path, newline="", encoding="utf-8") as f:
                reader = csv.reader(f)
                rows = list(reader)

            assert len(rows) == 2, f"Expected header + 1 data row, got {len(rows)} rows"
            assert rows[0] == EXPECTED_HEADER, f"Header mismatch: {rows[0]}"

            update_feature(feature_id, True)
        except Exception as e:
            update_feature(feature_id, False, str(e))
            raise


class TestCSVDualASR:
    """Verify CSV captures both primary and secondary ASR."""

    def test_dual_asr_all_fields(self, tmp_path):
        """With dual ASR, CSV row contains all 6 fields."""
        feature_id = "virtual-csv-dual-asr-all-fields"
        csv_path = tmp_path / "transcriptions.csv"
        try:
            from voice_input import _log_csv

            _log_csv(
                csv_path=csv_path,
                audio_path="/tmp/recording_20260322.wav",
                primary_asr="这是一个测试",
                secondary_asr="这是一个测试吧",
                polished="这是一个测试。",
                post_processor="gemini-merge",
            )

            with open(csv_path, newline="", encoding="utf-8") as f:
                reader = csv.DictReader(f)
                rows = list(reader)

            assert len(rows) == 1
            row = rows[0]
            assert row["primary_asr"] == "这是一个测试"
            assert row["secondary_asr"] == "这是一个测试吧"
            assert row["polished"] == "这是一个测试。"
            assert row["post_processor"] == "gemini-merge"
            assert row["audio_path"] == "/tmp/recording_20260322.wav"
            # timestamp should be a valid ISO-ish string
            assert len(row["timestamp"]) > 10, f"Timestamp too short: {row['timestamp']}"

            update_feature(feature_id, True)
        except Exception as e:
            update_feature(feature_id, False, str(e))
            raise


class TestCSVNoSecondary:
    """Verify CSV handles missing secondary ASR."""

    def test_no_secondary(self, tmp_path):
        """Without secondary model, secondary_asr is empty string."""
        feature_id = "virtual-csv-no-secondary"
        csv_path = tmp_path / "transcriptions.csv"
        try:
            from voice_input import _log_csv

            _log_csv(
                csv_path=csv_path,
                audio_path="/tmp/test.wav",
                primary_asr="你好世界",
                secondary_asr="",
                polished="你好，世界。",
                post_processor="gemini-fix",
            )

            with open(csv_path, newline="", encoding="utf-8") as f:
                reader = csv.DictReader(f)
                rows = list(reader)

            assert len(rows) == 1
            assert rows[0]["secondary_asr"] == ""
            assert rows[0]["primary_asr"] == "你好世界"
            assert rows[0]["polished"] == "你好，世界。"

            update_feature(feature_id, True)
        except Exception as e:
            update_feature(feature_id, False, str(e))
            raise


class TestCSVPPNone:
    """Verify CSV when post-processor is none."""

    def test_pp_none_polished_equals_primary(self, tmp_path):
        """With PP=none, polished column equals primary_asr."""
        feature_id = "virtual-csv-pp-none"
        csv_path = tmp_path / "transcriptions.csv"
        try:
            from voice_input import _log_csv

            _log_csv(
                csv_path=csv_path,
                audio_path="/tmp/test.wav",
                primary_asr="这是原文",
                secondary_asr="",
                polished="这是原文",
                post_processor="none",
            )

            with open(csv_path, newline="", encoding="utf-8") as f:
                reader = csv.DictReader(f)
                rows = list(reader)

            assert len(rows) == 1
            assert rows[0]["polished"] == rows[0]["primary_asr"]

            update_feature(feature_id, True)
        except Exception as e:
            update_feature(feature_id, False, str(e))
            raise


class TestCSVAppend:
    """Verify CSV appends, never overwrites."""

    def test_appends_not_overwrites(self, tmp_path):
        """Multiple log_csv calls append rows."""
        feature_id = "virtual-csv-appends-not-overwrites"
        csv_path = tmp_path / "transcriptions.csv"
        try:
            from voice_input import _log_csv

            _log_csv(
                csv_path=csv_path,
                audio_path="/tmp/first.wav",
                primary_asr="first",
                secondary_asr="",
                polished="First.",
                post_processor="none",
            )
            _log_csv(
                csv_path=csv_path,
                audio_path="/tmp/second.wav",
                primary_asr="second",
                secondary_asr="second too",
                polished="Second.",
                post_processor="gemini-merge",
            )

            with open(csv_path, newline="", encoding="utf-8") as f:
                reader = csv.DictReader(f)
                rows = list(reader)

            assert len(rows) == 2, f"Expected 2 data rows, got {len(rows)}"
            assert rows[0]["audio_path"] == "/tmp/first.wav"
            assert rows[1]["audio_path"] == "/tmp/second.wav"
            assert rows[1]["secondary_asr"] == "second too"

            update_feature(feature_id, True)
        except Exception as e:
            update_feature(feature_id, False, str(e))
            raise


class TestCSVEmptyText:
    """Verify empty transcription is skipped."""

    def test_empty_text_no_row(self, tmp_path):
        """Empty primary_asr does not write a CSV row."""
        feature_id = "virtual-csv-empty-text-no-row"
        csv_path = tmp_path / "transcriptions.csv"
        try:
            from voice_input import _log_csv

            _log_csv(
                csv_path=csv_path,
                audio_path="/tmp/test.wav",
                primary_asr="",
                secondary_asr="",
                polished="",
                post_processor="none",
            )

            if csv_path.exists():
                with open(csv_path, newline="", encoding="utf-8") as f:
                    reader = csv.DictReader(f)
                    rows = list(reader)
                assert len(rows) == 0, f"Expected 0 data rows for empty text, got {len(rows)}"

            update_feature(feature_id, True)
        except Exception as e:
            update_feature(feature_id, False, str(e))
            raise
