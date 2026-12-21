//! Wardex desktop shell.
//!
//! A small native program around the Python server: it starts and watches
//! the server, puts an icon in the menu bar or system tray, and shows the
//! web dashboard in a window. The dashboard itself is the one in
//! `apps/wardex-web`; nothing of it is duplicated here.

// No console window on Windows release builds.
#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

mod app;
mod cli_shim;
mod config;
mod data_folder;
#[cfg(unix)]
mod control;
mod dev;
mod gpu_cap;
mod hooks_pause;
mod i18n;
mod log;
mod net;
mod paths;
mod runtime;
mod server;
#[cfg(test)]
mod test_support;

fn main() {
    app::run();
}
