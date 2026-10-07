//! votype: global voice typing for Linux. The Rust port of the Python package votype/, module for module; the
//! black-box tests under tests/ (VOTYPE_CMD) prove the two behave the same.

mod argparse;
mod asr;
mod checks;
mod cli;
mod config;
mod daemon;
mod error;
mod http_client;
mod polish;
mod py;
mod py_unicode;
mod pyjson;
mod readline;
mod settings;
mod setup;
mod urlsplit;

use std::os::unix::ffi::OsStringExt;

fn main() {
    // Arguments that are not UTF-8 are read with U+FFFD in place of the bad bytes.
    let argv: Vec<String> = std::env::args_os()
        .skip(1)
        .map(|arg| String::from_utf8_lossy(&arg.into_vec()).into_owned())
        .collect();
    std::process::exit(cli::main(argv));
}
