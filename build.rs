// The version has one source, shared with the Python package: the `__version__ = "..."` line of
// votype/__init__.py (scripts/build-deb.sh and docker-sandbox/run-tests.sh read the same line). The binary gets
// it as the compile-time variable VOTYPE_VERSION, the built-in value of its version slot (src/version.rs), which
// scripts/build-deb.sh stamps with the package version.
use std::fs;

const VERSION_FILE: &str = "votype/__init__.py";
const PREFIX: &str = "__version__ = \"";

fn main() {
    println!("cargo:rerun-if-changed={VERSION_FILE}");
    let text = fs::read_to_string(VERSION_FILE).unwrap_or_else(|err| panic!("cannot read {VERSION_FILE}: {err}"));
    let version = text
        .lines()
        .find_map(|line| line.strip_prefix(PREFIX)?.strip_suffix('"'))
        .filter(|version| !version.is_empty() && !version.contains('"'))
        .unwrap_or_else(|| panic!("no `__version__ = \"...\"` line in {VERSION_FILE}"));
    println!("cargo:rustc-env=VOTYPE_VERSION={version}");
}
