"""Source checks: what the product's source code holds. Not black-box tests (those run any build as a process):
these read the source of each language the product is written in, and skip a language whose tree does not
exist.

Settings live only in settings.db (R6): no string in the code names a service port, a model or the key file.
`votype setup` is left out: its suggestions are prompts, never fallbacks. The black-box half of this rule is
tests/thin/test_settings_db.py::test_no_command_contacts_or_names_the_addresses_setup_suggests.
"""

import ast
import re
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
PYTHON_PACKAGE = REPO_ROOT / "votype"
RUST_SOURCES = REPO_ROOT / "src"
NEEDLES = ("8040", "8050", "8060", "8317", "gpt-5", "client_api_key")
# Rust tokens, scanned left to right: a comment, a raw string (r"...", r#"..."#), a string ("...", b"...") or a
# char literal ('"' must not start a string); whichever starts first wins, so "//" in a string is text.
RUST_TOKEN = re.compile(r'''(?P<comment>//[^\n]*|/\*.*?\*/)'''
                        r'''|b?r(?P<hashes>#*)"(?P<raw>.*?)"(?P=hashes)'''
                        r'''|b?"(?P<text>(?:[^"\\]|\\.)*)"'''
                        r'''|(?P<char>'(?:\\.[^']*|[^'\\\n])')''', re.DOTALL)


def python_strings(path: Path) -> list[str]:
    """The string values a module uses: every string constant except docstrings (notes may name a model)."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    docstrings = {id(node.body[0].value) for node in ast.walk(tree)
                  if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef))
                  and node.body and isinstance(node.body[0], ast.Expr)
                  and isinstance(node.body[0].value, ast.Constant)}
    return [node.value for node in ast.walk(tree)
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docstrings]


def rust_strings(source: str) -> list[str]:
    """The string literals of Rust source (raw strings as written, escapes left as they are); comments, doc
    comments too, left out."""
    return [match["raw"] if match["raw"] is not None else match["text"]
            for match in RUST_TOKEN.finditer(source) if match["raw"] is not None or match["text"] is not None]


def found(strings: list[str]) -> dict[str, list[str]]:
    return {needle: hits for needle in NEEDLES if (hits := [text for text in strings if needle in text])}


def test_rust_strings_reads_literals_and_skips_comments():
    source = ('/// default "http://127.0.0.1:8040/v1"\nconst A: &str = "x:8317"; // "8050"\n'
              'let b = r#"gpt-5 "quoted""#; /* "client_api_key" */ let c = b"\\"8060\\"";\n'
              "let q = '\"'; fn f<'a>(s: &'a str) {} let d = \"http://127.0.0.1:8040/v1\"; // end\n")
    assert rust_strings(source) == ["x:8317", 'gpt-5 "quoted"', '\\"8060\\"', "http://127.0.0.1:8040/v1"]


def test_the_python_code_holds_no_service_address():
    strings = [text for path in sorted(PYTHON_PACKAGE.glob("*.py"))
               if path.name != "setup.py"  # Setup's suggestions are prompts, never fallbacks
               for text in python_strings(path)]
    assert strings  # control: the package was read
    assert found(strings) == {}


def test_the_rust_code_holds_no_service_address():
    sources = sorted(RUST_SOURCES.rglob("*.rs")) if RUST_SOURCES.is_dir() else []
    if not sources:
        pytest.skip(f"no Rust source tree ({RUST_SOURCES.relative_to(REPO_ROOT)}/**/*.rs)")
    strings = [text for path in sources if path != RUST_SOURCES / "setup.rs"
               for text in rust_strings(path.read_text(encoding="utf-8"))]
    assert found(strings) == {}
