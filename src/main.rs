//! votype: global voice typing for Linux. The Rust port of the Python package votype/, module for module; the
//! black-box tests under tests/ (VOTYPE_CMD) prove the two behave the same.

mod argparse;
mod asr;
mod audio;
mod checks;
mod chinese;
mod cli;
mod config;
mod daemon;
mod daemon_cli;
mod desktop;
mod error;
mod hotkey;
mod http_client;
mod http_server;
mod logging;
mod pipeline;
mod polish;
mod py;
mod py_unicode;
mod pyjson;
mod pyjson_loads;
mod readline;
mod recorder;
mod recordings;
mod reporting;
mod resources;
mod settings;
mod settings_page;
mod setup;
mod subprocess;
mod tempfile;
mod training_data;
mod tray;
mod urlsplit;
mod version;
mod wave;

use std::os::unix::ffi::OsStringExt;

fn main() {
    // Arguments that are not UTF-8 are read with U+FFFD in place of the bad bytes.
    let argv: Vec<String> = std::env::args_os()
        .skip(1)
        .map(|arg| String::from_utf8_lossy(&arg.into_vec()).into_owned())
        .collect();
    std::process::exit(cli::main(argv));
}
