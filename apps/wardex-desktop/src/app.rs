//! The Tauri side of the shell: the tray icon, the one window, and the
//! commands the shell's own pages call.
//!
//! What the window shows
//!   - first run (no settings.json): the setup page, a local asset;
//!   - server running: the web dashboard, served by the Python server and
//!     signed in through `/admin/auto-login`;
//!   - anything else: the status page, a local asset with Start, Force
//!     Restart and the end of the server log.
//!
//! The dashboard is a remote page. It gets no access to the commands below:
//! Tauri only accepts them from the shell's own pages (see
//! `capabilities/default.json`).
//!
//! Threads: anything that can block (starting, stopping, a health wait)
//! runs off the main thread, and everything that touches the tray, the menu
//! or a window is posted to the main thread. The server's event callback
//! only posts, so no lock is ever held while the main thread is waited on.

use std::path::PathBuf;
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::{Arc, Mutex, MutexGuard};
use std::time::{Duration, Instant};

use serde::Serialize;
use tauri::image::Image;
use tauri::menu::{
    CheckMenuItemBuilder, Menu, MenuBuilder, MenuEvent, MenuItemBuilder, SubmenuBuilder,
};
use tauri::tray::{TrayIcon, TrayIconBuilder};
use tauri::webview::{DownloadEvent, NewWindowResponse, PageLoadEvent};
use tauri::{
    AppHandle, Emitter, Manager, RunEvent, Url, WebviewUrl, WebviewWindowBuilder, WindowEvent, Wry,
};
use tauri_plugin_dialog::{
    DialogExt, MessageDialogButtons, MessageDialogKind, MessageDialogResult,
};
use tauri_plugin_opener::OpenerExt;

use crate::cli_shim::{CliSetup, CliShim};
use crate::config::{self, KeyProblem};
use crate::hooks_pause::{self, MenuState};
use crate::i18n::{Lang, Table};
use crate::paths::Paths;
use crate::server::{Event, Options, PortConflict, Snapshot, StartResult, State, Supervisor};

const MAIN: &str = "main";
const TRAY: &str = "main";
const STATE_EVENT: &str = "shell-state";
const QUIT_GRACE: Duration = Duration::from_secs(8);

#[cfg(any(windows, target_os = "android"))]
const LOCAL_PAGE: &str = "http://tauri.localhost/index.html";
#[cfg(not(any(windows, target_os = "android")))]
const LOCAL_PAGE: &str = "tauri://localhost/index.html";

const TRAY_OUTLINE: &[u8] = include_bytes!("../icons/tray-outline.png");
const TRAY_FILLED: &[u8] = include_bytes!("../icons/tray-filled.png");

pub struct Shell {
    paths: Paths,
    base: PathBuf,
    supervisor: Supervisor,
    /// No settings.json yet: the window shows the setup page, there is no
    /// tray icon, and closing the window quits.
    first_run: AtomicBool,
    /// Setup just finished: stay on its last screen until the user opens
    /// the dashboard.
    hold_page: AtomicBool,
    quitting: AtomicBool,
    /// The data folder is being moved: the server is held stopped.
    moving: AtomicBool,
    tray: Mutex<Option<TrayIcon>>,
    tray_model: Mutex<Option<TrayModel>>,
    conflict: Mutex<Option<PortConflict>>,
    /// The failure the window was last opened for, so one failure opens it
    /// once.
    shown_failure: Mutex<Option<String>>,
    /// The key the setup page offers. Made once so reloading the page does
    /// not change it under the user.
    suggested_key: String,
}

fn lock<T>(mutex: &Mutex<T>) -> MutexGuard<'_, T> {
    mutex.lock().unwrap_or_else(|e| e.into_inner())
}

fn shell(app: &AppHandle) -> Arc<Shell> {
    app.state::<Arc<Shell>>().inner().clone()
}

impl Shell {
    fn lang(&self) -> Lang {
        let setting = config::read_settings(&self.base)
            .ok()
            .and_then(|s| s.ui_language);
        Lang::resolve(setting.as_deref(), sys_locale::get_locale().as_deref())
    }

    fn api_key(&self) -> Option<String> {
        std::env::var("WARDEX_API_KEY")
            .ok()
            .filter(|k| !k.is_empty())
            .or_else(|| {
                config::read_settings(&self.base)
                    .ok()
                    .and_then(|s| s.api_key().map(str::to_owned))
            })
    }

    /// The dashboard, signed in, landing on `redirect` (a path under /admin).
    fn dashboard_url(&self, redirect: Option<&str>) -> String {
        let snapshot = self.supervisor.snapshot();
        config::auto_login_url(
            &snapshot.host,
            snapshot.port,
            self.api_key().as_deref(),
            redirect.unwrap_or("/admin/dashboard"),
        )
    }

    /// True for pages served by the managed server.
    fn is_server_url(&self, url: &Url) -> bool {
        let snapshot = self.supervisor.snapshot();
        if url.scheme() != "http" || url.port_or_known_default() != Some(snapshot.port) {
            return false;
        }
        let host = url.host_str().unwrap_or("").trim_matches(['[', ']']);
        host == snapshot.host || host == config::LOOPBACK || host == "localhost"
    }
}

fn is_local_page(url: &Url) -> bool {
    url.scheme() == "tauri" || url.host_str() == Some("tauri.localhost")
}

// --- launch ------------------------------------------------------------

pub fn run() {
    let app = tauri::Builder::default()
        .plugin(tauri_plugin_dialog::init())
        .plugin(tauri_plugin_opener::init())
        .enable_macos_default_menu(false)
        .invoke_handler(tauri::generate_handler![
            shell_state,
            pick_model_dir,
            generate_key,
            welcome_start,
            open_dashboard,
            server_start,
            server_stop,
            server_force_restart,
            use_port_and_start,
            open_log,
        ])
        .on_menu_event(on_menu_event)
        .setup(|app| {
            setup(app.handle());
            Ok(())
        })
        .build(tauri::generate_context!())
        .expect("Wardex could not start");

    app.run(|app, event| match event {
        // Closing the last window is not quitting: the tray and the server
        // stay. Only "Quit Wardex" (or the system) ends the app.
        RunEvent::ExitRequested { api, .. } => {
            if !shell(app).quitting.load(Ordering::SeqCst) {
                api.prevent_exit();
            }
        }
        RunEvent::WindowEvent {
            label,
            event: WindowEvent::Destroyed,
            ..
        } if label == MAIN => on_window_destroyed(app),
        #[cfg(target_os = "macos")]
        RunEvent::Reopen { .. } => present_main(app, None),
        RunEvent::Exit => {
            let shell = shell(app);
            shell.supervisor.reap_sync(QUIT_GRACE);
            let _ = std::fs::remove_file(shell.paths.control_socket());
        }
        _ => {}
    });
}

fn setup(app: &AppHandle) {
    let paths = Paths::from_env();
    crate::log::init(&paths.shell_log());
    let base = paths.current_base_path();
    crate::log!(
        "Wardex {} starting; data folder {}",
        app.package_info().version,
        base.display()
    );

    let sink_app = app.clone();
    let supervisor = Supervisor::new(Options::from_env(
        paths.clone(),
        base.clone(),
        Arc::new(move |event| {
            // Never handle it here: the caller may be holding a lock.
            let app = sink_app.clone();
            let _ = sink_app.run_on_main_thread(move || on_server_event(&app, event));
        }),
    ));

    let first_run = !config::has_existing_config(&base);
    let shell = Arc::new(Shell {
        paths,
        base,
        supervisor,
        first_run: AtomicBool::new(first_run),
        hold_page: AtomicBool::new(false),
        quitting: AtomicBool::new(false),
        moving: AtomicBool::new(false),
        tray: Mutex::new(None),
        tray_model: Mutex::new(None),
        conflict: Mutex::new(None),
        shown_failure: Mutex::new(None),
        suggested_key: config::random_api_key(),
    });
    app.manage(shell.clone());

    if let Ok(menu) = build_app_menu(app, shell.lang()) {
        let _ = app.set_menu(menu);
    }
    start_control_server(&shell);
    crate::dev::install(app);
    install_signal_handlers(&shell);
    setup_cli(app);

    if first_run {
        // Setup only: no tray icon and no server until the user starts it.
        present_main(app, None);
        return;
    }

    install_tray(app);
    let auto_start = config::read_settings(&shell.base)
        .ok()
        .and_then(|s| s.auto_start_on_launch)
        .unwrap_or(true);
    if auto_start {
        let supervisor = shell.supervisor.clone();
        std::thread::spawn(move || {
            let _ = supervisor.start();
        });
    }
    // Menu-bar first: no window and no Dock icon until the user asks. The
    // policy changes one turn later, after the tray icon is registered.
    let later = app.clone();
    let _ = app.run_on_main_thread(move || {
        if later.get_webview_window(MAIN).is_none() {
            set_dock_icon(&later, false);
        }
    });
}

fn start_control_server(shell: &Arc<Shell>) {
    #[cfg(unix)]
    {
        let supervisor = shell.supervisor.clone();
        let base = shell.base.clone();
        let handler: crate::control::Handler = Arc::new(move |command| {
            crate::control::run(&supervisor, config::has_existing_config(&base), command)
        });
        match crate::control::ControlServer::start(&shell.paths.control_socket(), handler) {
            // Lives until the process ends; the socket file is removed on exit.
            Ok(server) => std::mem::forget(server),
            Err(err) => crate::log!("control socket failed to start: {err}"),
        }
    }
}

/// A terminal `kill`, Ctrl-C in a development run, or a closed terminal:
/// stop the server before going, so it is not left behind as an orphan.
fn install_signal_handlers(shell: &Arc<Shell>) {
    #[cfg(unix)]
    {
        use signal_hook::consts::{SIGHUP, SIGINT, SIGQUIT, SIGTERM};
        let Ok(mut signals) = signal_hook::iterator::Signals::new([SIGTERM, SIGINT, SIGHUP, SIGQUIT])
        else {
            crate::log!("signal handlers could not be installed");
            return;
        };
        let shell = shell.clone();
        std::thread::spawn(move || {
            if let Some(signal) = signals.forever().next() {
                crate::log!("signal {signal}: stopping the server and exiting");
                shell.supervisor.reap_sync(Duration::from_secs(5));
                let _ = std::fs::remove_file(shell.paths.control_socket());
                std::process::exit(128 + signal);
            }
        });
    }
}

// --- server events -------------------------------------------------------

fn on_server_event(app: &AppHandle, event: Event) {
    let shell = shell(app);
    // The app is on its way out and stops the server itself: nothing to
    // show, and no page to switch to.
    if shell.quitting.load(Ordering::SeqCst) {
        return;
    }
    match event {
        Event::State(snapshot) => {
            if matches!(snapshot.state, State::Starting | State::Running { .. }) {
                *lock(&shell.conflict) = None;
            }
            if matches!(snapshot.state, State::Running { .. }) {
                *lock(&shell.shown_failure) = None;
            }
            refresh_tray(app);
            emit_state(app);
            route_window(app, &snapshot);

            // A failure nobody is looking at: open the window on it, once.
            if let State::Failed { message } = &snapshot.state {
                if !shell.first_run.load(Ordering::SeqCst) {
                    let fresh = lock(&shell.shown_failure).as_deref() != Some(message.as_str());
                    if fresh {
                        *lock(&shell.shown_failure) = Some(message.clone());
                        present_main(app, None);
                    }
                }
            }
        }
        Event::PortConflict(conflict) => {
            *lock(&shell.conflict) = Some(conflict);
            emit_state(app);
        }
        Event::StartupNotice(message) => {
            let lang = shell.lang();
            app.dialog()
                .message(message)
                .title(lang.t("notice.title"))
                .kind(MessageDialogKind::Warning)
                .buttons(MessageDialogButtons::OkCustom(lang.t("dialog.ok").into()))
                .show(|_| {});
        }
    }
}

/// Keep the window on the page that matches the server: the dashboard while
/// it runs, the status page once it has stopped or failed.
fn route_window(app: &AppHandle, snapshot: &Snapshot) {
    let shell = shell(app);
    if shell.first_run.load(Ordering::SeqCst) || shell.hold_page.load(Ordering::SeqCst) {
        return;
    }
    let Some(window) = app.get_webview_window(MAIN) else {
        return;
    };
    let Ok(current) = window.url() else { return };
    let target = match snapshot.state {
        State::Running { .. } if !shell.is_server_url(&current) => shell.dashboard_url(None),
        State::Stopped | State::Failed { .. } if !is_local_page(&current) => LOCAL_PAGE.to_owned(),
        // Starting, stopping and "not responding" leave the page alone: the
        // dashboard handles a server restart it asked for by itself.
        _ => return,
    };
    if let Ok(url) = target.parse() {
        let _ = window.navigate(url);
    }
}

// --- window ----------------------------------------------------------------

fn set_dock_icon(app: &AppHandle, visible: bool) {
    #[cfg(target_os = "macos")]
    {
        let policy = if visible {
            tauri::ActivationPolicy::Regular
        } else {
            tauri::ActivationPolicy::Accessory
        };
        let _ = app.set_activation_policy(policy);
    }
    #[cfg(not(target_os = "macos"))]
    let _ = (app, visible);
}

enum Page {
    Dashboard,
    Local,
    Keep,
}

/// Where an open window should be when the user asks for it. `on_dashboard`
/// says whether it shows a page of the server now; `asked` whether a
/// particular dashboard page was asked for.
fn page_for(state: &State, on_dashboard: bool, asked: bool) -> Page {
    match state {
        State::Running { .. } if asked || !on_dashboard => Page::Dashboard,
        State::Running { .. } => Page::Keep,
        State::Stopped | State::Failed { .. } => Page::Local,
        // A restart is under way, or the server is busy. A dashboard that
        // is open stays: it picks up again by itself, and what the user
        // typed there is not thrown away.
        State::Starting | State::Stopping | State::Unresponsive { .. } if on_dashboard => {
            Page::Keep
        }
        State::Starting | State::Stopping | State::Unresponsive { .. } => Page::Local,
    }
}

/// Show the window, creating it if needed. `redirect` is a dashboard path
/// to land on; it is ignored while the server is not running. Main thread.
fn present_main(app: &AppHandle, redirect: Option<&str>) {
    let shell = shell(app);
    let in_setup =
        shell.first_run.load(Ordering::SeqCst) || shell.hold_page.load(Ordering::SeqCst);
    let state = shell.supervisor.snapshot().state;
    let running = matches!(state, State::Running { .. });
    let dashboard = (running && !in_setup).then(|| shell.dashboard_url(redirect));

    set_dock_icon(app, true);
    if let Some(window) = app.get_webview_window(MAIN) {
        let _ = window.unminimize();
        let _ = window.show();
        let _ = window.set_focus();
        let Ok(current) = window.url() else { return };
        let page = if in_setup {
            Page::Local
        } else {
            page_for(&state, shell.is_server_url(&current), redirect.is_some())
        };
        let target = match page {
            Page::Dashboard => dashboard,
            Page::Local => (!is_local_page(&current)).then(|| LOCAL_PAGE.to_owned()),
            Page::Keep => None,
        };
        if let Some(url) = target.and_then(|t| t.parse().ok()) {
            let _ = window.navigate(url);
        }
        return;
    }

    let url = match dashboard.and_then(|d| d.parse().ok()) {
        Some(url) => WebviewUrl::External(url),
        None => WebviewUrl::App("index.html".into()),
    };
    let nav_app = app.clone();
    let new_app = app.clone();
    let dl_app = app.clone();
    let load_app = app.clone();
    let built = WebviewWindowBuilder::new(app, MAIN, url)
        .title("Wardex")
        .inner_size(1280.0, 860.0)
        .min_inner_size(820.0, 560.0)
        .center()
        .on_navigation(move |url| {
            if is_internal(&nav_app, url) {
                return true;
            }
            open_external(&nav_app, url);
            false
        })
        // The dashboard opens some links in a new tab. There are no tabs
        // here: pages of the dashboard stay in the window, the rest go to
        // the browser.
        .on_new_window(move |url, _features| {
            if is_internal(&new_app, &url) {
                if let Some(window) = new_app.get_webview_window(MAIN) {
                    let _ = window.navigate(url);
                }
            } else {
                open_external(&new_app, &url);
            }
            NewWindowResponse::Deny
        })
        .on_download(move |_webview, event| on_download(&dl_app, event))
        .on_page_load(move |window, payload| {
            if matches!(payload.event(), PageLoadEvent::Finished) {
                crate::log!("page loaded: {}", without_query(payload.url()));
                sign_in_again(&load_app, &window, payload.url());
                crate::dev::on_page_load(&window);
            }
        })
        .build();
    match built {
        Ok(window) => {
            let _ = window.set_focus();
        }
        Err(err) => crate::log!("could not open the window: {err}"),
    }
}

/// The dashboard's sign-in page: `/admin`, where it sends a visitor with no
/// session.
fn is_login_page(url: &Url) -> bool {
    matches!(url.path(), "/admin" | "/admin/")
}

/// The dashboard's session lasts a day. When it runs out, the dashboard
/// sends the window to its sign-in page and asks for the API key, which
/// this program already has: sign in again instead.
fn sign_in_again(app: &AppHandle, window: &tauri::WebviewWindow, url: &Url) {
    static LAST: Mutex<Option<Instant>> = Mutex::new(None);
    let shell = shell(app);
    if !is_login_page(url) || !shell.is_server_url(url) || shell.api_key().is_none() {
        return;
    }
    // A key the server refuses lands here again. Trying once in a while,
    // not every time, leaves the user on the sign-in page instead of in a
    // loop.
    let mut last = lock(&LAST);
    if last.is_some_and(|at| at.elapsed() < Duration::from_secs(30)) {
        return;
    }
    *last = Some(Instant::now());
    crate::log!("the dashboard session has ended: signing in again");
    if let Ok(target) = shell.dashboard_url(None).parse() {
        let _ = window.navigate(target);
    }
}

/// A URL for the log. The query is left out: it can carry the API key.
fn without_query(url: &Url) -> String {
    let mut shown = url.clone();
    shown.set_query(None);
    shown.set_fragment(None);
    shown.to_string()
}

fn is_internal(app: &AppHandle, url: &Url) -> bool {
    match url.scheme() {
        "tauri" | "about" | "blob" | "data" => true,
        "http" | "https" => is_local_page(url) || shell(app).is_server_url(url),
        _ => false,
    }
}

fn open_external(app: &AppHandle, url: &Url) {
    if !matches!(url.scheme(), "http" | "https" | "mailto") {
        crate::log!("refused to open {}: scheme not allowed", url.scheme());
        return;
    }
    crate::log!("opening in the browser: {}", without_query(url));
    if let Err(err) = app.opener().open_url(url.as_str(), None::<&str>) {
        crate::log!("could not open {}: {err}", without_query(url));
    }
}

/// Save downloads to the Downloads folder and show the file afterwards,
/// since the window has no download list of its own.
fn on_download(app: &AppHandle, event: DownloadEvent<'_>) -> bool {
    static LAST: Mutex<Option<PathBuf>> = Mutex::new(None);
    match event {
        DownloadEvent::Requested { destination, .. } => {
            let name = destination
                .file_name()
                .map(|n| n.to_string_lossy().into_owned())
                .filter(|n| !n.is_empty())
                .unwrap_or_else(|| "wardex-download".into());
            if let Ok(dir) = app.path().download_dir() {
                // The download fails outright if the folder is not there.
                let _ = std::fs::create_dir_all(&dir);
                *destination = unused_name(&dir, &name);
            }
            crate::log!("download: saving {name} to the Downloads folder");
            *lock(&LAST) = Some(destination.clone());
        }
        DownloadEvent::Finished { success, path, .. } => {
            // macOS does not report the path, so remember the one chosen above.
            let saved = path.or_else(|| lock(&LAST).take());
            crate::log!("download {}", if success { "finished" } else { "failed" });
            if let (true, Some(file)) = (success, saved) {
                let _ = app.opener().reveal_item_in_dir(file);
            }
        }
        _ => {}
    }
    true
}

/// `report.csv`, then `report (1).csv`, `report (2).csv`, ...
fn unused_name(dir: &std::path::Path, name: &str) -> PathBuf {
    let first = dir.join(name);
    if !first.exists() {
        return first;
    }
    let (stem, ext) = match name.rsplit_once('.') {
        Some((stem, ext)) if !stem.is_empty() => (stem, format!(".{ext}")),
        _ => (name, String::new()),
    };
    (1..)
        .map(|n| dir.join(format!("{stem} ({n}){ext}")))
        .find(|candidate| !candidate.exists())
        .expect("an unused file name exists")
}

fn on_window_destroyed(app: &AppHandle) {
    let shell = shell(app);
    shell.hold_page.store(false, Ordering::SeqCst);
    if shell.first_run.load(Ordering::SeqCst) {
        // Setup was closed before it finished. Nothing was written and no
        // server runs, so leave completely; the next launch starts over.
        shell.quitting.store(true, Ordering::SeqCst);
        app.exit(0);
        return;
    }
    if !shell.quitting.load(Ordering::SeqCst) {
        set_dock_icon(app, false);
    }
}

// --- tray and menus --------------------------------------------------------

#[derive(Clone, Debug, PartialEq)]
struct TrayModel {
    lang: Lang,
    state: &'static str,
    port: u16,
    hooks: MenuState,
    /// Whether "Move Data Folder…" can be used: not while a move runs, and
    /// not when WARDEX_BASE_PATH decides the folder.
    can_move: bool,
}

impl Shell {
    fn tray_model(&self) -> TrayModel {
        let snapshot = self.supervisor.snapshot();
        let moving = self.moving.load(Ordering::SeqCst);
        TrayModel {
            lang: self.lang(),
            state: if moving { "moving" } else { snapshot.state.name() },
            port: snapshot.port,
            hooks: hooks_pause::menu_state(&self.base, &self.paths.home),
            can_move: !moving && base_path_from_env().is_none(),
        }
    }
}

fn build_tray_menu(app: &AppHandle, model: &TrayModel) -> tauri::Result<Menu<Wry>> {
    let lang = model.lang;
    let text = |key: &str| lang.t(key);
    let item = |id: &str, key: &str, enabled: bool| {
        MenuItemBuilder::with_id(id, text(key))
            .enabled(enabled)
            .build(app)
    };
    let running = model.state == "running";

    let status = match model.state {
        "running" => lang.tf("tray.status.running", &[("port", &model.port.to_string())]),
        other => text(&format!("tray.status.{other}")).to_owned(),
    };
    let mut menu = MenuBuilder::new(app)
        .item(&MenuItemBuilder::with_id("status", status).enabled(false).build(app)?)
        .separator();

    if matches!(model.state, "failed" | "unresponsive") {
        menu = menu.item(&item("force_restart", "tray.force_restart", true)?);
    }
    if matches!(model.state, "running" | "starting" | "stopping" | "unresponsive") {
        menu = menu.item(&item("stop", "tray.stop", model.state != "stopping")?);
    }
    if matches!(model.state, "stopped" | "failed") {
        menu = menu.item(&item("start", "tray.start", true)?);
    }

    menu = menu
        .separator()
        .item(&item("open", "tray.open", true)?)
        .item(&item("chat", "tray.chat", running)?);
    if model.hooks.visible {
        menu = menu.item(
            &CheckMenuItemBuilder::with_id("pause_hooks", text("tray.pause_hooks"))
                .checked(model.hooks.paused)
                .build(app)?,
        );
    }
    menu.separator()
        .item(&item("settings", "tray.settings", running)?)
        .item(&item("move_data", "tray.move_data", model.can_move)?)
        .item(&item("open_log", "tray.open_log", true)?)
        .item(&item("about", "tray.about", true)?)
        .separator()
        .item(&item("quit", "tray.quit", true)?)
        .build()
}

/// The menu bar menu shown while the window is open. Cmd-Q closes the
/// window instead of quitting, so a slip of the hand never stops a server
/// in the middle of an answer. Quitting is in the tray menu.
fn build_app_menu(app: &AppHandle, lang: Lang) -> tauri::Result<Menu<Wry>> {
    let close = MenuItemBuilder::with_id("close_window", lang.t("menu.close_window"))
        .accelerator("CmdOrCtrl+Q")
        .build(app)?;
    let about = MenuItemBuilder::with_id("about", lang.t("tray.about")).build(app)?;
    let reload = MenuItemBuilder::with_id("reload", lang.t("menu.reload"))
        .accelerator("CmdOrCtrl+R")
        .build(app)?;

    let application = SubmenuBuilder::new(app, "Wardex")
        .item(&about)
        .separator()
        .services()
        .separator()
        .hide()
        .hide_others()
        .show_all()
        .separator()
        .item(&close)
        .build()?;
    let edit = SubmenuBuilder::new(app, lang.t("menu.edit"))
        .undo()
        .redo()
        .separator()
        .cut()
        .copy()
        .paste()
        .select_all()
        .build()?;
    let view = SubmenuBuilder::new(app, lang.t("menu.view"))
        .item(&reload)
        .fullscreen()
        .build()?;
    let window = SubmenuBuilder::new(app, lang.t("menu.window"))
        .minimize()
        .close_window()
        .build()?;
    MenuBuilder::new(app)
        .item(&application)
        .item(&edit)
        .item(&view)
        .item(&window)
        .build()
}

fn tray_icon(state: &str) -> Option<Image<'static>> {
    let bytes = if matches!(state, "running" | "unresponsive") {
        TRAY_FILLED
    } else {
        TRAY_OUTLINE
    };
    Image::from_bytes(bytes).ok()
}

fn install_tray(app: &AppHandle) {
    let shell = shell(app);
    if lock(&shell.tray).is_some() {
        return;
    }
    let model = shell.tray_model();
    let mut builder = TrayIconBuilder::with_id(TRAY)
        .tooltip("Wardex")
        .show_menu_on_left_click(true);
    // A template image: macOS recolours it for a light or dark menu bar.
    if let Some(icon) = tray_icon(model.state) {
        builder = builder.icon_templated(icon);
    }
    match build_tray_menu(app, &model) {
        Ok(menu) => builder = builder.menu(&menu),
        Err(err) => crate::log!("tray menu failed: {err}"),
    }
    match builder.build(app) {
        Ok(tray) => {
            *lock(&shell.tray) = Some(tray);
            *lock(&shell.tray_model) = Some(model);
        }
        Err(err) => {
            crate::log!("tray icon failed: {err}");
            return;
        }
    }

    // The pause item and the language depend on files other programs
    // write, so look again every few seconds.
    let ticker = app.clone();
    std::thread::spawn(move || loop {
        std::thread::sleep(Duration::from_secs(3));
        let app = ticker.clone();
        if ticker.run_on_main_thread(move || refresh_tray(&app)).is_err() {
            return;
        }
    });
}

/// Rebuild the tray menu when what it shows has changed. Main thread.
fn refresh_tray(app: &AppHandle) {
    let shell = shell(app);
    let tray = lock(&shell.tray);
    let Some(tray) = tray.as_ref() else { return };
    let model = shell.tray_model();
    let previous = lock(&shell.tray_model).clone();
    if previous.as_ref() == Some(&model) {
        return;
    }
    match build_tray_menu(app, &model) {
        Ok(menu) => {
            let _ = tray.set_menu(Some(menu));
        }
        Err(err) => crate::log!("tray menu failed: {err}"),
    }
    let _ = tray.set_icon_templated(tray_icon(model.state));
    if previous.map(|p| p.lang) != Some(model.lang) {
        if let Ok(menu) = build_app_menu(app, model.lang) {
            let _ = app.set_menu(menu);
        }
        emit_state(app);
    }
    *lock(&shell.tray_model) = Some(model);
}

fn on_menu_event(app: &AppHandle, event: MenuEvent) {
    match event.id().as_ref() {
        "start" => in_background(app, |shell| {
            let _ = shell.supervisor.start();
        }),
        "stop" => in_background(app, |shell| shell.supervisor.stop()),
        "force_restart" => in_background(app, |shell| {
            let _ = shell.supervisor.force_restart();
        }),
        "open" => present_main(app, None),
        "chat" => present_main(app, Some("/admin/chat")),
        "settings" => present_main(app, Some("/admin/dashboard?tab=settings")),
        "pause_hooks" => toggle_hooks_pause(app),
        "move_data" => move_data_folder(app),
        "open_log" => open_server_log(app),
        "about" => show_about(app),
        "close_window" => {
            if let Some(window) = app.get_webview_window(MAIN) {
                let _ = window.close();
            }
        }
        "reload" => {
            if let Some(window) = app.get_webview_window(MAIN) {
                let _ = window.reload();
            }
        }
        "quit" => quit(app),
        _ => {}
    }
}

fn in_background(app: &AppHandle, work: impl FnOnce(Arc<Shell>) + Send + 'static) {
    let shell = shell(app);
    std::thread::spawn(move || work(shell));
}

pub(crate) fn quit(app: &AppHandle) {
    let shell = shell(app);
    if shell.quitting.swap(true, Ordering::SeqCst) {
        return;
    }
    crate::log!("quit requested");
    let app = app.clone();
    std::thread::spawn(move || {
        shell.supervisor.reap_sync(QUIT_GRACE);
        app.exit(0);
    });
}

fn toggle_hooks_pause(app: &AppHandle) {
    let shell = shell(app);
    let pause = !hooks_pause::is_paused(&shell.base);
    if let Err(err) = hooks_pause::set_paused(pause, &shell.base) {
        crate::log!("agent hooks pause toggle failed: {err}");
        let lang = shell.lang();
        app.dialog()
            .message(format!("{err}\n\n{}", lang.t("pause.failed.hint")))
            .title(lang.t("pause.failed.title"))
            .kind(MessageDialogKind::Warning)
            .buttons(MessageDialogButtons::OkCustom(lang.t("dialog.ok").into()))
            .show(|_| {});
    }
    refresh_tray(app);
}

fn base_path_from_env() -> Option<String> {
    std::env::var(crate::paths::BASE_PATH_ENV)
        .ok()
        .filter(|v| !v.trim().is_empty())
}

/// "Move Data Folder…": pick an empty folder, confirm, stop the server, move
/// the files, save the new location and start Wardex again from there.
/// Everything this process holds (the supervisor, the hooks pause file, the
/// control socket's view) was set up for the old folder, so a fresh start is
/// the simple way to switch.
fn move_data_folder(app: &AppHandle) {
    let shell = shell(app);
    if shell.moving.load(Ordering::SeqCst) || base_path_from_env().is_some() {
        return;
    }
    let app = app.clone();
    std::thread::spawn(move || {
        let lang = shell.lang();
        let from = shell.base.clone();
        let warn = |title: &str, body: String| {
            app.dialog()
                .message(body)
                .title(title)
                .kind(MessageDialogKind::Warning)
                .buttons(MessageDialogButtons::OkCustom(lang.t("dialog.ok").into()))
                .blocking_show();
        };

        let picked = app
            .dialog()
            .file()
            .set_title(lang.t("move.pick"))
            .set_can_create_directories(true)
            .set_directory(from.parent().unwrap_or(&from))
            .blocking_pick_folder()
            .and_then(|picked| picked.into_path().ok());
        let Some(to) = picked else { return };
        if let Err(problem) =
            crate::data_folder::check(&from, &to, &shell.paths.default_base_path())
        {
            let body = match &problem {
                crate::data_folder::Problem::Same => lang.t("move.problem.same").to_owned(),
                crate::data_folder::Problem::Inside => lang.t("move.problem.inside").to_owned(),
                crate::data_folder::Problem::NotEmpty(_) => lang.tf(
                    "move.problem.not_empty",
                    &[("names", &problem.to_string())],
                ),
            };
            warn(lang.t("move.failed.title"), body);
            return;
        }
        let (from_text, to_text) = (from.display().to_string(), to.display().to_string());
        let confirmed = app
            .dialog()
            .message(lang.tf("move.confirm.body", &[("from", &from_text), ("to", &to_text)]))
            .title(lang.t("move.confirm.title"))
            .kind(MessageDialogKind::Info)
            .buttons(MessageDialogButtons::OkCancelCustom(
                lang.t("move.confirm.ok").into(),
                lang.t("dialog.cancel").into(),
            ))
            .blocking_show();
        if confirmed {
            perform_move(&app, &shell, to);
        }
    });
}

#[cfg(debug_assertions)]
pub(crate) fn dev_move(app: &AppHandle, to: PathBuf) {
    perform_move(app, &shell(app), to);
}

/// The move itself, once the folder is chosen and confirmed. Blocks; not
/// on the main thread.
pub(crate) fn perform_move(app: &AppHandle, shell: &Arc<Shell>, to: PathBuf) {
    if shell.moving.swap(true, Ordering::SeqCst) {
        return;
    }
    let lang = shell.lang();
    let from = shell.base.clone();
    let (from_text, to_text) = (from.display().to_string(), to.display().to_string());
    crate::log!("moving the data folder from {from_text} to {to_text}");
    let refresh = app.clone();
    let _ = app.run_on_main_thread(move || refresh_tray(&refresh));
    let was_up = !matches!(
        shell.supervisor.snapshot().state,
        State::Stopped | State::Failed { .. }
    );
    shell.supervisor.hold(lang.t("move.busy"));
    shell.supervisor.stop();

    // Save the new location first: if the files then fail to move, the
    // old value goes back, and nothing has to be moved back.
    let default = shell.paths.default_base_path();
    let before = shell.paths.read_bootstrap_base_path();
    let custom = (to != default).then_some(to.as_path());
    let result = shell.paths.write_bootstrap_base_path(custom).and_then(|()| {
        crate::data_folder::move_files(&from, &to, &default).inspect_err(|_| {
            if let Err(err) = shell.paths.write_bootstrap_base_path(before.as_deref()) {
                crate::log!("could not restore the base-path file: {err}");
            }
        })
    });
    match result {
        Ok(moved) => {
            if let Err(err) = crate::data_folder::finish(&from, moved) {
                crate::log!("old data folder not fully removed: {err}");
            }
            crate::log!("data folder moved; starting again from {to_text}");
            shell.quitting.store(true, Ordering::SeqCst);
            let restart = app.clone();
            let _ = app.run_on_main_thread(move || restart.request_restart());
        }
        Err(err) => {
            crate::log!("moving the data folder failed: {err}");
            shell.supervisor.release();
            shell.moving.store(false, Ordering::SeqCst);
            if was_up {
                let _ = shell.supervisor.start();
            }
            let refresh = app.clone();
            let _ = app.run_on_main_thread(move || refresh_tray(&refresh));
            app.dialog()
                .message(lang.tf(
                    "move.failed.body",
                    &[("error", &err.to_string()), ("from", &from_text)],
                ))
                .title(lang.t("move.failed.title"))
                .kind(MessageDialogKind::Warning)
                .buttons(MessageDialogButtons::OkCustom(lang.t("dialog.ok").into()))
                .blocking_show();
        }
    }
}

fn open_server_log(app: &AppHandle) {
    let log = shell(app).paths.server_log();
    if let Err(err) = app
        .opener()
        .open_path(log.display().to_string(), None::<&str>)
    {
        crate::log!("could not open {}: {err}", log.display());
    }
}

fn show_about(app: &AppHandle) {
    let lang = shell(app).lang();
    let version = app.package_info().version.to_string();
    app.dialog()
        .message(lang.tf("about.body", &[("version", &version)]))
        .title("Wardex")
        .kind(MessageDialogKind::Info)
        .buttons(MessageDialogButtons::OkCustom(lang.t("dialog.ok").into()))
        .show(|_| {});
}

// --- the `wardex` command ----------------------------------------------------

/// Install the terminal command and, when a shell file would need a change,
/// ask first. Only from an app bundle: a development build has no CLI to
/// point at.
fn setup_cli(app: &AppHandle) {
    let Some(bundle) = crate::runtime::bundle_root() else {
        return;
    };
    let app = app.clone();
    std::thread::spawn(move || {
        let shell = shell(&app);
        let cli = Arc::new(CliShim::from_env(shell.paths.clone()));
        let setup = match cli.ensure(&bundle) {
            Ok(setup) => setup,
            Err(err) => {
                crate::log!("CLI shim setup failed: {err}");
                return;
            }
        };
        if matches!(setup, CliSetup::Ready { .. }) || cli.prompt_suppressed() {
            return;
        }
        // After launch has settled, so the question is not lost behind it.
        std::thread::sleep(Duration::from_secs(2));
        let lang = shell.lang();
        crate::log!("asking whether to add the wardex command to the shell PATH");
        let (title, body, confirm) = match &setup {
            CliSetup::NeedsShellPath { reason } => {
                let mut body = lang.t("cli.path.body").to_owned();
                if !reason.is_empty() {
                    body.push_str("\n\n");
                    body.push_str(reason);
                }
                (
                    lang.t("cli.path.title").to_owned(),
                    body,
                    lang.t("cli.path.confirm"),
                )
            }
            CliSetup::LegacyPublicLink {
                path,
                shell_path_installed,
            } => {
                let folder = path
                    .parent()
                    .map(|p| p.display().to_string())
                    .unwrap_or_default();
                let (next, confirm) = if *shell_path_installed {
                    ("cli.legacy.body.installed", "cli.legacy.confirm.installed")
                } else {
                    ("cli.legacy.body.missing", "cli.legacy.confirm.missing")
                };
                (
                    lang.tf("cli.legacy.title", &[("folder", &folder)]),
                    format!(
                        "{}\n\n{}",
                        lang.tf("cli.legacy.body", &[("path", &path.display().to_string())]),
                        lang.t(next)
                    ),
                    lang.t(confirm),
                )
            }
            CliSetup::Ready { .. } => return,
        };
        let never = lang.t("cli.never");
        let failed_title = lang.t("cli.failed.title");
        let ok = lang.t("dialog.ok");
        let dialog_app = app.clone();
        app.dialog()
            .message(body)
            .title(title)
            .kind(MessageDialogKind::Info)
            // Closing the dialog counts as the last button, so that one is
            // the harmless choice.
            .buttons(MessageDialogButtons::YesNoCancelCustom(
                confirm.into(),
                never.into(),
                lang.t("cli.later").into(),
            ))
            .show_with_result(move |result| {
                let chose = |label: &str| matches!(&result, MessageDialogResult::Custom(l) if l == label);
                if chose(never) {
                    cli.suppress_prompt_forever();
                    return;
                }
                if !chose(confirm) && !matches!(result, MessageDialogResult::Yes) {
                    return;
                }
                // Add the PATH block first, so a failed write leaves an old
                // link working.
                let outcome = cli.ensure_shell_path_export().and_then(|_| match &setup {
                    CliSetup::LegacyPublicLink { path, .. } => cli.remove_legacy_public_link(path),
                    _ => Ok(()),
                });
                if let Err(err) = outcome {
                    crate::log!("CLI path setup failed: {err}");
                    dialog_app
                        .dialog()
                        .message(err.to_string())
                        .title(failed_title)
                        .kind(MessageDialogKind::Warning)
                        .buttons(MessageDialogButtons::OkCustom(ok.into()))
                        .show(|_| {});
                }
            });
    });
}

// --- what the shell's pages see ------------------------------------------------

#[derive(Clone, Serialize)]
struct ServerView {
    state: &'static str,
    message: Option<String>,
    host: String,
    port: u16,
    pid: Option<i32>,
    url: String,
}

#[derive(Clone, Serialize)]
struct ConflictView {
    pid: Option<i32>,
    is_wardex: bool,
}

#[derive(Clone, Serialize)]
struct WelcomeView {
    port: u16,
    model_dir: String,
    api_key: String,
    settings_path: String,
}

#[derive(Clone, Serialize)]
struct ShellView {
    /// "welcome" or "status".
    view: &'static str,
    /// Setup has finished and its last screen is still up.
    setup_done: bool,
    lang: &'static str,
    strings: &'static Table,
    version: String,
    server: ServerView,
    conflict: Option<ConflictView>,
    log_path: String,
    log_tail: Option<String>,
    welcome: WelcomeView,
}

fn shell_view(app: &AppHandle) -> ShellView {
    let shell = shell(app);
    let snapshot = shell.supervisor.snapshot();
    let lang = shell.lang();
    let first_run = shell.first_run.load(Ordering::SeqCst);
    let setup_done = shell.hold_page.load(Ordering::SeqCst);
    let troubled = matches!(
        snapshot.state,
        State::Failed { .. } | State::Unresponsive { .. }
    );
    let conflict = lock(&shell.conflict).as_ref().map(|c| ConflictView {
        pid: c.pid,
        is_wardex: c.is_wardex,
    });
    ShellView {
        view: if first_run || setup_done { "welcome" } else { "status" },
        setup_done,
        lang: lang.code(),
        strings: lang.table(),
        version: app.package_info().version.to_string(),
        server: ServerView {
            state: snapshot.state.name(),
            message: snapshot.state.message().map(str::to_owned),
            url: config::http_url(&snapshot.host, snapshot.port, ""),
            host: snapshot.host,
            port: snapshot.port,
            pid: snapshot.pid,
        },
        conflict,
        log_path: snapshot.log_path.display().to_string(),
        log_tail: troubled.then(|| log_tail(&snapshot.log_path)),
        welcome: WelcomeView {
            port: snapshot.port,
            model_dir: config::default_model_dir(&shell.base),
            api_key: shell.suggested_key.clone(),
            settings_path: crate::paths::settings_file(&shell.base)
                .display()
                .to_string(),
        },
    }
}

fn emit_state(app: &AppHandle) {
    if app.get_webview_window(MAIN).is_some() {
        let _ = app.emit(STATE_EVENT, shell_view(app));
    }
}

/// The last 40 lines of the server log, reading at most its last 32 KiB.
fn log_tail(path: &std::path::Path) -> String {
    use std::io::{Read, Seek, SeekFrom};
    const WINDOW: u64 = 32 * 1024;
    let Ok(mut file) = std::fs::File::open(path) else {
        return String::new();
    };
    let len = file.metadata().map(|m| m.len()).unwrap_or(0);
    let _ = file.seek(SeekFrom::Start(len.saturating_sub(WINDOW)));
    let mut bytes = Vec::new();
    let _ = file.read_to_end(&mut bytes);
    let text = String::from_utf8_lossy(&bytes);
    let mut lines: Vec<&str> = text.lines().collect();
    // The first line is probably cut in half when the window starts mid-file.
    if len > WINDOW && !lines.is_empty() {
        lines.remove(0);
    }
    let start = lines.len().saturating_sub(40);
    lines[start..].join("\n")
}

// --- commands ----------------------------------------------------------------
//
// Called by the shell's own pages only. Each one that can block is async
// and hands the work to a blocking thread.

async fn blocking<T: Send + 'static>(work: impl FnOnce() -> T + Send + 'static) -> Result<T, String> {
    tauri::async_runtime::spawn_blocking(work)
        .await
        .map_err(|err| err.to_string())
}

#[tauri::command]
fn shell_state(app: AppHandle) -> ShellView {
    let view = shell_view(&app);
    crate::log!("page asked for state: view {}, server {}", view.view, view.server.state);
    view
}

#[tauri::command]
fn generate_key() -> String {
    config::random_api_key()
}

#[tauri::command]
async fn pick_model_dir(app: AppHandle) -> Result<Option<String>, String> {
    let lang = shell(&app).lang();
    blocking(move || {
        app.dialog()
            .file()
            .set_title(lang.t("welcome.model_dir.pick"))
            .set_can_create_directories(true)
            .blocking_pick_folder()
            .and_then(|picked| picked.into_path().ok())
            .map(|path| path.display().to_string())
    })
    .await
}

#[derive(Serialize)]
struct WelcomeDone {
    url: String,
    running: bool,
}

/// Write the first settings.json and start the server. On a taken port the
/// user fixes the port on the same screen and tries again.
#[tauri::command]
async fn welcome_start(
    app: AppHandle,
    port: String,
    model_dir: String,
    api_key: String,
) -> Result<WelcomeDone, String> {
    blocking(move || {
        let shell = shell(&app);
        let lang = shell.lang();
        let port = parse_port(&port).ok_or_else(|| lang.t("error.invalid_port").to_owned())?;
        let api_key = api_key.trim().to_owned();
        config::check_api_key(&api_key).map_err(|problem| {
            lang.t(match problem {
                KeyProblem::TooShort => "error.key_too_short",
                KeyProblem::Whitespace => "error.key_whitespace",
                KeyProblem::NotPrintableAscii => "error.key_non_ascii",
            })
            .to_owned()
        })?;
        let model_dir = match model_dir.trim() {
            "" => config::default_model_dir(&shell.base),
            given => shell.paths.normalize(given).display().to_string(),
        };

        std::fs::create_dir_all(&shell.base)
            .map_err(|e| lang.tf("error.mkdir_failed", &[("error", &e.to_string())]))?;
        // A default install keeps no override; a custom one is recorded so
        // a launch from Finder and the terminal command find it again.
        let custom = (shell.base != shell.paths.default_base_path()).then_some(shell.base.as_path());
        let _ = shell.paths.write_bootstrap_base_path(custom);
        config::write_first_run(
            &shell.base,
            &config::FirstRun {
                port,
                model_dir,
                api_key,
            },
        )
        .map_err(|e| lang.tf("error.save_failed", &[("error", &e.to_string())]))?;

        let port_text = port.to_string();
        match shell.supervisor.start() {
            Ok(StartResult::Started | StartResult::AlreadyRunning) => {}
            Ok(StartResult::PortConflict(conflict)) => {
                let key = if conflict.is_wardex {
                    "error.port_in_use_wardex"
                } else {
                    "error.port_in_use"
                };
                return Err(lang.tf(key, &[("port", &port_text)]));
            }
            Err(message) => return Err(lang.tf("error.start_failed", &[("error", &message)])),
        }

        // Give the server a moment to answer; the last screen copes with
        // either outcome, so a slow start does not hold the user here.
        let deadline = Instant::now() + Duration::from_secs(8);
        let mut snapshot = shell.supervisor.snapshot();
        while Instant::now() < deadline && matches!(snapshot.state, State::Starting) {
            std::thread::sleep(Duration::from_millis(100));
            snapshot = shell.supervisor.snapshot();
        }
        if let State::Failed { message } = &snapshot.state {
            return Err(lang.tf("error.start_failed", &[("error", message)]));
        }

        shell.hold_page.store(true, Ordering::SeqCst);
        shell.first_run.store(false, Ordering::SeqCst);
        let tray_app = app.clone();
        let _ = app.run_on_main_thread(move || {
            install_tray(&tray_app);
            emit_state(&tray_app);
        });
        Ok(WelcomeDone {
            url: config::http_url(&snapshot.host, snapshot.port, ""),
            running: matches!(snapshot.state, State::Running { .. }),
        })
    })
    .await?
}

fn parse_port(text: &str) -> Option<u16> {
    text.trim().parse::<u16>().ok().filter(|port| *port != 0)
}

/// Leave the last setup screen: to the dashboard if the server is up, to
/// the status page while it is still starting.
#[tauri::command]
fn open_dashboard(app: AppHandle) {
    let shell = shell(&app);
    shell.hold_page.store(false, Ordering::SeqCst);
    let main = app.clone();
    let _ = app.run_on_main_thread(move || {
        emit_state(&main);
        present_main(&main, None);
    });
}

#[tauri::command]
async fn server_start(app: AppHandle) -> Result<(), String> {
    blocking(move || shell(&app).supervisor.start().map(|_| ())).await?
}

#[tauri::command]
async fn server_stop(app: AppHandle) -> Result<(), String> {
    blocking(move || shell(&app).supervisor.stop()).await
}

#[tauri::command]
async fn server_force_restart(app: AppHandle) -> Result<(), String> {
    blocking(move || shell(&app).supervisor.force_restart().map(|_| ())).await?
}

/// The way out of a port another program holds: save a different port and
/// start. Only while the server is not running; a running server owns
/// settings.json.
#[tauri::command]
async fn use_port_and_start(app: AppHandle, port: String) -> Result<(), String> {
    blocking(move || {
        let shell = shell(&app);
        let lang = shell.lang();
        let port = parse_port(&port).ok_or_else(|| lang.t("status.port.invalid").to_owned())?;
        let state = shell.supervisor.snapshot().state;
        if !matches!(state, State::Stopped | State::Failed { .. }) {
            return Err(lang.t("error.server_running").to_owned());
        }
        config::write_port(&shell.base, port)
            .map_err(|e| lang.tf("error.save_failed", &[("error", &e.to_string())]))?;
        shell.supervisor.start().map(|_| ())
    })
    .await?
}

#[tauri::command]
fn open_log(app: AppHandle) {
    open_server_log(&app);
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_log_never_shows_a_query() {
        let url: Url = "http://127.0.0.1:8000/admin/auto-login?redirect=%2Fadmin&key=secret#x"
            .parse()
            .unwrap();
        assert_eq!(without_query(&url), "http://127.0.0.1:8000/admin/auto-login");
    }

    #[test]
    fn an_open_dashboard_is_left_alone_during_a_restart() {
        let running = State::Running { pid: 1 };
        let failed = State::Failed { message: "x".into() };
        let busy = [State::Starting, State::Stopping, State::Unresponsive { pid: 1 }];

        assert!(matches!(page_for(&running, true, false), Page::Keep));
        assert!(matches!(page_for(&running, true, true), Page::Dashboard));
        assert!(matches!(page_for(&running, false, false), Page::Dashboard));
        for state in &busy {
            assert!(matches!(page_for(state, true, false), Page::Keep), "{state:?}");
            assert!(matches!(page_for(state, true, true), Page::Keep), "{state:?}");
            assert!(matches!(page_for(state, false, false), Page::Local), "{state:?}");
        }
        for state in [&State::Stopped, &failed] {
            assert!(matches!(page_for(state, true, true), Page::Local), "{state:?}");
            assert!(matches!(page_for(state, false, false), Page::Local), "{state:?}");
        }
    }

    #[test]
    fn only_the_bare_admin_path_is_the_login_page() {
        for login in ["http://127.0.0.1:8000/admin", "http://127.0.0.1:8000/admin/"] {
            assert!(is_login_page(&login.parse().unwrap()), "{login}");
        }
        for other in [
            "http://127.0.0.1:8000/admin/dashboard",
            "http://127.0.0.1:8000/admin/chat",
            "http://127.0.0.1:8000/admin/auto-login?key=x",
            "http://127.0.0.1:8000/",
        ] {
            assert!(!is_login_page(&other.parse().unwrap()), "{other}");
        }
    }

    #[test]
    fn local_pages_are_recognised_on_every_platform() {
        assert!(is_local_page(&"tauri://localhost/index.html".parse().unwrap()));
        assert!(is_local_page(&"http://tauri.localhost/index.html".parse().unwrap()));
        assert!(is_local_page(&LOCAL_PAGE.parse().unwrap()));
        assert!(!is_local_page(&"http://127.0.0.1:8000/admin".parse().unwrap()));
        assert!(!is_local_page(&"https://example.com/".parse().unwrap()));
    }

    #[test]
    fn ports_must_be_1_to_65535() {
        assert_eq!(parse_port(" 8000 "), Some(8000));
        assert_eq!(parse_port("65535"), Some(65535));
        for bad in ["0", "65536", "-1", "80a", "", "8 000"] {
            assert_eq!(parse_port(bad), None, "{bad:?}");
        }
    }

    #[test]
    fn downloads_never_overwrite_a_file() {
        let dir = tempfile::tempdir().unwrap();
        assert_eq!(unused_name(dir.path(), "report.csv"), dir.path().join("report.csv"));
        std::fs::write(dir.path().join("report.csv"), "").unwrap();
        assert_eq!(unused_name(dir.path(), "report.csv"), dir.path().join("report (1).csv"));
        std::fs::write(dir.path().join("report (1).csv"), "").unwrap();
        assert_eq!(unused_name(dir.path(), "report.csv"), dir.path().join("report (2).csv"));
        std::fs::write(dir.path().join("notes"), "").unwrap();
        assert_eq!(unused_name(dir.path(), "notes"), dir.path().join("notes (1)"));
        std::fs::write(dir.path().join(".env"), "").unwrap();
        assert_eq!(unused_name(dir.path(), ".env"), dir.path().join(".env (1)"));
    }

    #[test]
    fn log_tail_keeps_the_last_forty_whole_lines() {
        let dir = tempfile::tempdir().unwrap();
        let file = dir.path().join("server.log");
        assert_eq!(log_tail(&file), "");
        let lines: Vec<String> = (1..=100).map(|n| format!("line {n}")).collect();
        std::fs::write(&file, lines.join("\n")).unwrap();
        let tail = log_tail(&file);
        assert_eq!(tail.lines().count(), 40);
        assert!(tail.starts_with("line 61\n"));
        assert!(tail.ends_with("line 100"));

        // A long file: the window starts mid-line, and that half line is dropped.
        let long: Vec<String> = (1..=5000).map(|n| format!("entry number {n:05}")).collect();
        std::fs::write(&file, long.join("\n")).unwrap();
        let tail = log_tail(&file);
        assert_eq!(tail.lines().count(), 40);
        assert!(tail.lines().all(|l| l.len() == "entry number 00000".len()), "{tail}");
        assert!(tail.ends_with("entry number 05000"));
    }
}
