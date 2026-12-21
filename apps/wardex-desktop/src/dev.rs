//! Hooks for driving the real window from a test. Development builds only:
//! in a release build both functions do nothing and no environment variable
//! is read.
//!
//! `WARDEX_DEV_EVAL=<file>`   run the file's script in every page the window
//!                           loads (the setup page can be clicked through).
//! `WARDEX_DEV_PROBE=<file>`  every second, if the file has changed, run its
//!                           script in the window and write what it returns,
//!                           as JSON, to `<file>.out`. A file holding only
//!                           `//close-window` closes the window instead, and
//!                           `//quit` does what "Quit Wardex" in the menu does.
//!                           `//move-data <folder>` moves the data folder there
//!                           as "Move Data Folder…" does, without its dialogs.

use tauri::{AppHandle, WebviewWindow};

#[cfg(debug_assertions)]
pub fn on_page_load(window: &WebviewWindow) {
    if let Some(script) =
        std::env::var_os("WARDEX_DEV_EVAL").and_then(|path| std::fs::read_to_string(path).ok())
    {
        let _ = window.eval(script);
    }
}

#[cfg(debug_assertions)]
pub fn install(app: &AppHandle) {
    use std::path::PathBuf;
    use std::time::{Duration, SystemTime};
    use tauri::Manager;

    let Some(probe) = std::env::var_os("WARDEX_DEV_PROBE").map(PathBuf::from) else {
        return;
    };
    let app = app.clone();
    std::thread::spawn(move || {
        let mut seen: Option<SystemTime> = None;
        loop {
            std::thread::sleep(Duration::from_secs(1));
            let modified = std::fs::metadata(&probe).and_then(|m| m.modified()).ok();
            if modified.is_none() || modified == seen {
                continue;
            }
            let Ok(script) = std::fs::read_to_string(&probe) else {
                continue;
            };
            seen = modified;
            let out = probe.with_extension("out");
            let main = app.clone();
            if let Some(to) = script.trim().strip_prefix("//move-data ") {
                // Once only: the Wardex that starts after the move reads
                // this file too.
                let _ = std::fs::write(&probe, "");
                let (main, to) = (app.clone(), PathBuf::from(to.trim()));
                std::thread::spawn(move || crate::app::dev_move(&main, to));
                continue;
            }
            let _ = app.run_on_main_thread(move || {
                if script.trim() == "//quit" {
                    crate::app::quit(&main);
                    return;
                }
                let Some(window) = main.get_webview_window("main") else {
                    let _ = std::fs::write(&out, "\"no window\"");
                    return;
                };
                if script.trim() == "//close-window" {
                    let _ = window.close();
                    let _ = std::fs::write(&out, "\"closed\"");
                    return;
                }
                let _ = window.eval_with_callback(script, move |result| {
                    let _ = std::fs::write(&out, result);
                });
            });
        }
    });
}

#[cfg(not(debug_assertions))]
pub fn on_page_load(_window: &WebviewWindow) {}

#[cfg(not(debug_assertions))]
pub fn install(_app: &AppHandle) {}
