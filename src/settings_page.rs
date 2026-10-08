//! The settings web page (votype/settings_page.py), served by the daemon on 127.0.0.1 only.
//!
//! STUB until the settings page slice (branch rust/slice-settings-page) is merged: that branch replaces this file
//! with the real server behind the same interface. Here the page is not in this Rust build yet: no server runs and
//! url() is None, so the daemon answers `votype settings page` that it does not serve the page.

use crate::config::ConfigRoot;
use crate::error::Error;

/// A running settings page server.
pub struct SettingsPage;

impl SettingsPage {
    /// Bind 127.0.0.1:0 and serve the page for this root.
    pub fn start(_root: &ConfigRoot) -> Result<SettingsPage, Error> {
        Ok(SettingsPage)
    }

    /// The page's address with its token (what the tray opens); None: not in this Rust build yet.
    pub fn url(&self) -> Option<String> {
        None
    }

    pub fn stop(&self) {}
}
