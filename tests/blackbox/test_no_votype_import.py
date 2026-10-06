"""No test imports votype: tests run votype only as a process (tests/votype_cmd.py), so they can run a
Rust build unchanged.

The modules below still import it; each one leaves this list when its group is converted to black-box
tests. A module not on the list that imports votype fails this test, and so does a listed module that no
longer imports it (take it off the list).
"""

import ast
from pathlib import Path

TESTS = Path(__file__).resolve().parents[1]
STILL_IMPORTING = {
    "features/conftest.py",
    "real/asr_contract.py",
    "real/long_recordings.py",
    "real/phoneme_polish.py",
    "real/polish_contract.py",
    "real/services.py",
    "thin/conftest.py",
    "thin/daemon_harness.py",
    "thin/test_cli_commands.py",
    "thin/test_config_root.py",
    "thin/test_daemon.py",
    "thin/test_daemon_signals.py",
    "thin/test_daemon_start.py",
    "thin/test_daemon_units.py",
    "thin/test_desktop.py",
    "thin/test_failure_reporting.py",
    "thin/test_hotkey.py",
    "thin/test_kitty_chunks.py",
    "thin/test_long_recordings.py",
    "thin/test_no_filler_removal.py",
    "thin/test_no_signal.py",
    "thin/test_package.py",
    "thin/test_paste_typing.py",
    "thin/test_phoneme_polish.py",
    "thin/test_polish_off.py",
    "thin/test_recorder_fallback.py",
    "thin/test_settings_checks.py",
    "thin/test_settings_cli.py",
    "thin/test_settings_db.py",
    "thin/test_settings_page.py",
    "thin/test_settings_store.py",
    "thin/test_short_transcript.py",
    "thin/test_step_times.py",
    "thin/test_transcribe_cli.py",
}


def is_votype(module: str) -> bool:
    return module == "votype" or module.startswith("votype.")


def votype_imports(source: str) -> list[int]:
    """Line numbers importing votype: import/from statements anywhere, importlib.import_module, __import__."""
    lines = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import) and any(is_votype(alias.name) for alias in node.names):
            lines.append(node.lineno)
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and is_votype(node.module or ""):
            lines.append(node.lineno)
        elif (isinstance(node, ast.Call) and node.args and isinstance(node.args[0], ast.Constant)
              and isinstance(node.args[0].value, str) and is_votype(node.args[0].value)
              and ((isinstance(node.func, ast.Name) and node.func.id == "__import__")
                   or (isinstance(node.func, ast.Attribute) and node.func.attr == "import_module"))):
            lines.append(node.lineno)
    return sorted(lines)


def python_files() -> list[Path]:
    """Every .py file under tests/, and the scripts without the suffix that start with a Python shebang."""
    found = []
    for path in sorted(TESTS.rglob("*")):
        if not path.is_file() or "node_modules" in path.parts:
            continue
        if path.suffix == ".py":
            found.append(path)
        elif not path.suffix:
            with open(path, "rb") as f:
                first = f.readline(200)
            if first.startswith(b"#!") and b"python" in first:
                found.append(path)
    return found


def importing_modules() -> dict[str, list[int]]:
    found = {}
    for path in python_files():
        lines = votype_imports(path.read_text(encoding="utf-8"))
        if lines:
            found[path.relative_to(TESTS).as_posix()] = lines
    return found


def test_no_new_module_imports_votype():
    new = {name: lines for name, lines in importing_modules().items() if name not in STILL_IMPORTING}
    assert not new, ("these test modules import votype; run it as a process with tests/votype_cmd.py instead "
                     f"(module: lines): {new}")


def test_converted_modules_leave_the_list():
    converted = sorted(STILL_IMPORTING - set(importing_modules()))
    assert not converted, f"no longer import votype; take them off STILL_IMPORTING: {converted}"


def test_the_check_finds_every_kind_of_import():
    source = ("import votype\nfrom votype.cli import main\nimport os, votype.daemon\n"
              "def f():\n    from votype import settings\n"
              "importlib.import_module('votype.tray')\n__import__('votype')\n"
              "import votypes\nfrom . import votype\nprint('votype')\n")
    assert votype_imports(source) == [1, 2, 3, 5, 6, 7]
