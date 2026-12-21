//! Owns the `wardex serve` child process.
//!
//! States
//!   stopped -start()-> starting -/health 200-> running -/health fails x3-> unresponsive
//!                         |                       |  ^                          |
//!                         |                       |  +-------/health 200--------+
//!                         |                       +- process exits -> auto-restart
//!                         +- process exits during startup -> auto-restart
//!
//!   stop()          : any -> stopping -> SIGTERM -> wait up to 10 s -> SIGKILL -> stopped
//!   force_restart() : any -> SIGKILL -> start()
//!   a crash         : restart after 5 s, 10 s, 20 s; give up after 3 attempts.
//!                     The count resets after 60 s of a healthy server.
//!
//! The child is `<python> -m wardex.cli serve --base-path <base> --port <port>`
//! with stdout and stderr appended to the server log. The server restarts
//! itself by exiting (POST /admin/api/server/restart), which lands in the
//! crash path above.
//!
//! Locking: `ops` serializes start, stop and restart. `shared` guards the
//! state and is only held briefly, never across a probe, a signal wait or an
//! event. Events go out after both are released where possible, and the
//! receiver must not call back into a blocking method.

use std::fs::{self, OpenOptions};
use std::path::PathBuf;
use std::process::{Child, Command, ExitStatus, Stdio};
use std::sync::{Arc, Condvar, Mutex, MutexGuard};
use std::time::{Duration, Instant};

use crate::config::{self, connectable_host, LOOPBACK};
use crate::net;
use crate::paths::Paths;
use crate::runtime::PythonRuntime;

#[derive(Clone, Debug, PartialEq)]
pub enum State {
    Stopped,
    Starting,
    Running { pid: i32 },
    Stopping,
    Unresponsive { pid: i32 },
    Failed { message: String },
}

impl State {
    /// The word the CLI and the status page use.
    pub fn name(&self) -> &'static str {
        match self {
            State::Stopped => "stopped",
            State::Starting => "starting",
            State::Running { .. } => "running",
            State::Stopping => "stopping",
            State::Unresponsive { .. } => "unresponsive",
            State::Failed { .. } => "failed",
        }
    }

    pub fn is_running_like(&self) -> bool {
        matches!(self, State::Running { .. } | State::Unresponsive { .. })
    }

    pub fn message(&self) -> Option<&str> {
        match self {
            State::Failed { message } => Some(message),
            _ => None,
        }
    }
}

#[derive(Clone, Debug, PartialEq)]
pub struct PortConflict {
    pub pid: Option<i32>,
    pub is_wardex: bool,
}

#[derive(Clone, Debug, PartialEq)]
pub enum StartResult {
    Started,
    AlreadyRunning,
    PortConflict(PortConflict),
}

#[derive(Clone, Debug, PartialEq)]
pub struct Snapshot {
    pub state: State,
    pub bind_address: String,
    /// The address to connect to; never a wildcard.
    pub host: String,
    pub port: u16,
    pub pid: Option<i32>,
    pub base_path: PathBuf,
    pub log_path: PathBuf,
}

#[derive(Clone, Debug)]
pub enum Event {
    State(Snapshot),
    PortConflict(PortConflict),
    /// The server changed a saved setting at startup and says why.
    StartupNotice(String),
}

pub type Sink = Arc<dyn Fn(Event) + Send + Sync>;

#[derive(Clone, Debug)]
pub struct Timing {
    pub health_interval: Duration,
    /// Poll faster until the first healthy answer, so startup shows promptly.
    pub starting_interval: Duration,
    pub max_health_failures: u32,
    pub stop_grace: Duration,
    pub kill_wait: Duration,
    pub backoff_base: Duration,
    pub max_restarts: u32,
    pub stable_threshold: Duration,
}

impl Default for Timing {
    fn default() -> Self {
        Self {
            health_interval: Duration::from_secs(5),
            starting_interval: Duration::from_secs(1),
            max_health_failures: 3,
            stop_grace: Duration::from_secs(10),
            kill_wait: Duration::from_secs(2),
            backoff_base: Duration::from_secs(5),
            max_restarts: 3,
            stable_threshold: Duration::from_secs(60),
        }
    }
}

pub struct Options {
    pub paths: Paths,
    pub runtime: Result<PythonRuntime, String>,
    pub base_path: PathBuf,
    pub bind_address: String,
    pub port: u16,
    /// `WARDEX_HOST` and `WARDEX_PORT`: development overrides that win over
    /// settings.json.
    pub env_host: Option<String>,
    pub env_port: Option<String>,
    /// `WARDEX_DEV_SERVER_SCRIPT`: run `<python> <script> --host .. --port ..`
    /// instead of the real server.
    pub dev_script: Option<String>,
    pub timing: Timing,
    pub sink: Sink,
}

impl Options {
    pub fn from_env(paths: Paths, base_path: PathBuf, sink: Sink) -> Self {
        let env = |name: &str| std::env::var(name).ok().filter(|v| !v.is_empty());
        let saved = config::read_settings(&base_path).unwrap_or_default();
        let env_host = env("WARDEX_HOST");
        let env_port = env("WARDEX_PORT");
        let bind_address = env_host
            .clone()
            .or(saved.host)
            .unwrap_or_else(|| LOOPBACK.to_owned());
        let port = env_port
            .as_deref()
            .and_then(|p| p.parse::<i64>().ok())
            .or(saved.port)
            .and_then(|p| u16::try_from(p).ok())
            .filter(|p| *p != 0)
            .unwrap_or(config::DEFAULT_PORT);
        Self {
            paths,
            runtime: PythonRuntime::resolve(),
            base_path,
            bind_address,
            port,
            env_host,
            env_port,
            dev_script: env("WARDEX_DEV_SERVER_SCRIPT"),
            timing: Timing::default(),
            sink,
        }
    }
}

/// How many automatic restarts are left. The count resets once the server
/// has been healthy for `stable_threshold`.
#[derive(Clone, Debug)]
pub struct AutoRestartBudget {
    max_attempts: u32,
    stable_threshold: Duration,
    attempts: u32,
    healthy_since: Option<Instant>,
}

impl AutoRestartBudget {
    pub fn new(max_attempts: u32, stable_threshold: Duration) -> Self {
        Self {
            max_attempts,
            stable_threshold,
            attempts: 0,
            healthy_since: None,
        }
    }

    pub fn record_healthy(&mut self, now: Instant) {
        let since = *self.healthy_since.get_or_insert(now);
        if self.attempts > 0 && now.duration_since(since) >= self.stable_threshold {
            self.attempts = 0;
            self.healthy_since = Some(now);
        }
    }

    /// The number of this restart (1-based), or `None` when none are left.
    pub fn consume_restart(&mut self, now: Instant) -> Option<u32> {
        if let Some(since) = self.healthy_since {
            if now.duration_since(since) >= self.stable_threshold {
                self.attempts = 0;
            }
        }
        self.healthy_since = None;
        if self.attempts >= self.max_attempts {
            return None;
        }
        self.attempts += 1;
        Some(self.attempts)
    }

    pub fn reset(&mut self) {
        self.attempts = 0;
        self.healthy_since = None;
    }
}

struct Shared {
    state: State,
    bind_address: String,
    port: u16,
    pid: Option<i32>,
    /// Bumped at every spawn; threads of an older child stop when it moves.
    generation: u64,
    /// Set by stop, force restart and quit so the exit is not taken for a crash.
    expecting_exit: bool,
    /// The expected exit is the first half of a forced restart: say nothing,
    /// the next thing anyone should hear is "starting".
    quiet_exit: bool,
    /// The app is going away: nothing may be started any more. Set by
    /// `reap_sync` and never cleared.
    closed: bool,
    /// Why nothing may start for now (the data folder is being moved).
    /// Unlike `closed`, this is lifted again.
    held: Option<String>,
    failures: u32,
    budget: AutoRestartBudget,
    notice: Option<PathBuf>,
}

struct Inner {
    paths: Paths,
    runtime: Result<PythonRuntime, String>,
    base_path: PathBuf,
    env_host: Option<String>,
    env_port: Option<String>,
    dev_script: Option<String>,
    timing: Timing,
    sink: Sink,
    ops: Mutex<()>,
    shared: Mutex<Shared>,
    /// Signalled when the child exits or a new one is spawned.
    changed: Condvar,
}

#[derive(Clone)]
pub struct Supervisor(Arc<Inner>);

impl Supervisor {
    pub fn new(options: Options) -> Self {
        let budget = AutoRestartBudget::new(
            options.timing.max_restarts,
            options.timing.stable_threshold,
        );
        Self(Arc::new(Inner {
            paths: options.paths,
            runtime: options.runtime,
            base_path: options.base_path,
            env_host: options.env_host,
            env_port: options.env_port,
            dev_script: options.dev_script,
            timing: options.timing,
            sink: options.sink,
            ops: Mutex::new(()),
            shared: Mutex::new(Shared {
                state: State::Stopped,
                bind_address: options.bind_address,
                port: options.port,
                pid: None,
                generation: 0,
                expecting_exit: false,
                quiet_exit: false,
                closed: false,
                held: None,
                failures: 0,
                budget,
                notice: None,
            }),
            changed: Condvar::new(),
        }))
    }

    pub fn snapshot(&self) -> Snapshot {
        self.snapshot_of(&self.shared())
    }

    #[cfg(test)]
    pub fn base_path(&self) -> &PathBuf {
        &self.0.base_path
    }

    /// Start the server. `Ok(PortConflict)` when the port is taken; `Err`
    /// for unusable settings or a failed spawn. Either way the state says so.
    pub fn start(&self) -> Result<StartResult, String> {
        let mut events = Vec::new();
        let result = {
            let _ops = self.ops();
            self.start_inner(&mut events)
        };
        self.emit(events);
        result
    }

    /// Refuse every start, from any caller, until `release`. `reason` is
    /// the error a refused start returns.
    pub fn hold(&self, reason: &str) {
        self.shared().held = Some(reason.to_owned());
    }

    pub fn release(&self) {
        self.shared().held = None;
    }

    /// SIGTERM, wait for the grace period, then SIGKILL.
    pub fn stop(&self) {
        let _ops = self.ops();
        let mut events = Vec::new();
        let target = {
            let mut s = self.shared();
            if s.pid.is_none() && !matches!(s.state, State::Starting) && !s.state.is_running_like()
            {
                return;
            }
            self.update(&mut s, State::Stopping, &mut events);
            s.expecting_exit = true;
            s.pid.map(|pid| (pid, s.generation))
        };
        self.emit(std::mem::take(&mut events));

        if let Some((pid, generation)) = target {
            sys::terminate(pid);
            if !self.wait_exit(generation, self.0.timing.stop_grace) {
                crate::log!("server pid {pid} ignored SIGTERM; sending SIGKILL");
                sys::kill(pid);
                self.wait_exit(generation, self.0.timing.kill_wait);
            }
        }

        {
            let mut s = self.shared();
            if s.pid.is_none() {
                s.expecting_exit = false;
            }
            self.update(&mut s, State::Stopped, &mut events);
        }
        self.emit(events);
    }

    /// SIGKILL without waiting for a clean shutdown, then start again.
    pub fn force_restart(&self) -> Result<StartResult, String> {
        let mut events = Vec::new();
        let result = {
            let _ops = self.ops();
            if let Some(reason) = self.shared().held.clone() {
                return Err(reason);
            }
            let target = {
                let mut s = self.shared();
                s.expecting_exit = true;
                s.quiet_exit = true;
                s.pid.map(|pid| (pid, s.generation))
            };
            if let Some((pid, generation)) = target {
                sys::kill(pid);
                self.wait_exit(generation, self.0.timing.kill_wait);
            }
            {
                let mut s = self.shared();
                s.budget.reset();
                s.failures = 0;
                if s.pid.is_none() {
                    s.expecting_exit = false;
                    s.quiet_exit = false;
                }
                // Quietly, so the status does not flash "stopped" in between.
                s.state = State::Stopped;
            }
            self.start_inner(&mut events)
        };
        self.emit(events);
        result
    }

    /// Stop the child without the `ops` lock, for the moment the app itself
    /// is going away. Returns when the child is gone or `timeout` has passed.
    ///
    /// Nothing starts after this, not even a restart that was already
    /// counting down after a crash: a server started in the last moment of
    /// the app's life would outlive it.
    pub fn reap_sync(&self, timeout: Duration) {
        let pid = {
            let mut s = self.shared();
            s.closed = true;
            s.expecting_exit = true;
            s.pid
        };
        let Some(pid) = pid else { return };
        sys::terminate(pid);
        let deadline = Instant::now() + timeout;
        while Instant::now() < deadline && sys::alive(pid) {
            std::thread::sleep(Duration::from_millis(100));
        }
        if sys::alive(pid) {
            sys::kill(pid);
        }
        // The exit handler may never run now, so clean up here as well.
        crate::gpu_cap::remove_leftover(&self.0.base_path, pid);
    }

    // --- start -------------------------------------------------------------

    fn start_inner(&self, events: &mut Vec<Event>) -> Result<StartResult, String> {
        {
            let s = self.shared();
            if s.closed {
                return Err("Wardex is quitting.".into());
            }
            if let Some(reason) = &s.held {
                return Err(reason.clone());
            }
            if matches!(s.state, State::Starting) || s.state.is_running_like() {
                return Ok(StartResult::AlreadyRunning);
            }
        }

        let runtime = match &self.0.runtime {
            Ok(runtime) => runtime.clone(),
            Err(message) => return self.fail(message.clone(), events),
        };

        // The dashboard may have changed host or port since the last start.
        let saved = match config::read_settings(&self.0.base_path) {
            Ok(saved) => saved,
            Err(err) => return self.fail(format!("Cannot read settings: {err}"), events),
        };
        let (bind_address, port) = {
            let s = self.shared();
            let bind = self
                .0
                .env_host
                .clone()
                .or(saved.host)
                .unwrap_or_else(|| s.bind_address.clone());
            let port = self
                .0
                .env_port
                .as_deref()
                .and_then(|p| p.parse::<i64>().ok())
                .or(saved.port)
                .unwrap_or(i64::from(s.port));
            (bind, port)
        };
        let Some(port) = u16::try_from(port).ok().filter(|p| *p != 0) else {
            return self.fail("Port must be a number between 1 and 65535.".into(), events);
        };
        {
            let mut s = self.shared();
            s.bind_address = bind_address.clone();
            s.port = port;
        }

        let host = connectable_host(&bind_address);
        if net::port_in_use(&host, port) {
            let conflict = PortConflict {
                pid: net::find_owner_pid(port),
                is_wardex: net::is_wardex_on_port(&host, port),
            };
            let mut s = self.shared();
            let mut message = format!("Port {port} in use");
            if conflict.is_wardex {
                message.push_str(" (Wardex server already running)");
            }
            self.update(&mut s, State::Failed { message }, events);
            events.push(Event::PortConflict(conflict.clone()));
            return Ok(StartResult::PortConflict(conflict));
        }

        match self.spawn(&runtime, &bind_address, port) {
            Ok((child, notice)) => {
                let pid = child.id() as i32;
                let generation = {
                    let mut s = self.shared();
                    s.generation += 1;
                    s.pid = Some(pid);
                    s.expecting_exit = false;
                    s.failures = 0;
                    s.notice = Some(notice);
                    self.update(&mut s, State::Starting, events);
                    s.generation
                };
                self.0.changed.notify_all();
                crate::log!("server started: pid {pid}, port {port}");

                let waiter = self.clone();
                std::thread::spawn(move || waiter.wait_for_exit(generation, pid, child));
                let health = self.clone();
                std::thread::spawn(move || health.health_loop(generation));
                Ok(StartResult::Started)
            }
            Err(message) => self.fail(format!("spawn failed: {message}"), events),
        }
    }

    fn fail(&self, message: String, events: &mut Vec<Event>) -> Result<StartResult, String> {
        crate::log!("server start failed: {message}");
        let mut s = self.shared();
        self.update(
            &mut s,
            State::Failed {
                message: message.clone(),
            },
            events,
        );
        Err(message)
    }

    fn spawn(
        &self,
        runtime: &PythonRuntime,
        bind_address: &str,
        port: u16,
    ) -> Result<(Child, PathBuf), String> {
        fs::create_dir_all(&self.0.base_path).map_err(|e| e.to_string())?;
        let log_path = self.0.paths.server_log();
        if let Some(dir) = log_path.parent() {
            fs::create_dir_all(dir).map_err(|e| e.to_string())?;
        }
        let log = OpenOptions::new()
            .create(true)
            .append(true)
            .open(&log_path)
            .map_err(|e| format!("{}: {e}", log_path.display()))?;
        let log_err = log.try_clone().map_err(|e| e.to_string())?;

        // One file per launch: the server writes it when it had to change a
        // saved setting, and the shell shows the text.
        let notice = {
            let mut s = self.shared();
            if let Some(previous) = s.notice.take() {
                let _ = fs::remove_file(previous);
            }
            std::env::temp_dir().join(format!(
                "wardex-startup-{}-{}.txt",
                std::process::id(),
                s.generation + 1
            ))
        };
        let _ = fs::remove_file(&notice);

        let args: Vec<String> = match &self.0.dev_script {
            Some(script) => vec![
                script.clone(),
                "--host".into(),
                bind_address.to_owned(),
                "--port".into(),
                port.to_string(),
            ],
            None => vec![
                "-m".into(),
                "wardex.cli".into(),
                "serve".into(),
                "--base-path".into(),
                self.0.base_path.display().to_string(),
                "--port".into(),
                port.to_string(),
            ],
        };
        let parent_env = std::env::vars_os().filter_map(|(key, value)| {
            Some((key.into_string().ok()?, value.into_string().ok()?))
        });

        let mut command = Command::new(&runtime.executable);
        command
            .args(&args)
            .env_clear()
            .envs(runtime.environment(parent_env))
            .env("WARDEX_STARTUP_NOTICE_PATH", &notice)
            .stdin(Stdio::null())
            .stdout(log)
            .stderr(log_err);
        sys::keep_only_stdio(&mut command);
        let child = command
            .spawn()
            .map_err(|e| format!("{}: {e}", runtime.executable.display()))?;
        Ok((child, notice))
    }

    // --- exit and restart --------------------------------------------------

    fn wait_for_exit(&self, generation: u64, pid: i32, mut child: Child) {
        let how = match child.wait() {
            Ok(status) => describe_exit(status),
            Err(err) => format!("wait failed: {err}"),
        };
        crate::log!("server pid {pid} exited: {how}");
        crate::gpu_cap::remove_leftover(&self.0.base_path, pid);

        let mut events = Vec::new();
        {
            let mut s = self.shared();
            if s.generation != generation {
                return;
            }
            s.pid = None;
            let expected = std::mem::take(&mut s.expecting_exit);
            let quiet = std::mem::take(&mut s.quiet_exit);
            self.consume_notice(&mut s, &mut events);
            if expected && quiet {
                s.state = State::Stopped;
            } else if expected {
                self.update(&mut s, State::Stopped, &mut events);
            } else {
                match s.state {
                    State::Starting => self.try_auto_restart(
                        &mut s,
                        format!("Server exited ({how}) during startup"),
                        &mut events,
                    ),
                    State::Running { .. } | State::Unresponsive { .. } => {
                        self.try_auto_restart(&mut s, format!("Server exited ({how})"), &mut events)
                    }
                    _ => self.update(&mut s, State::Stopped, &mut events),
                }
            }
        }
        self.0.changed.notify_all();
        self.emit(events);
    }

    fn try_auto_restart(&self, s: &mut Shared, reason: String, events: &mut Vec<Event>) {
        let Some(attempt) = s.budget.consume_restart(Instant::now()) else {
            let message = format!(
                "{reason}. Auto-restart failed after {} attempts.",
                self.0.timing.max_restarts
            );
            self.update(s, State::Failed { message }, events);
            return;
        };
        s.failures = 0;
        let backoff = self.0.timing.backoff_base * (1 << (attempt - 1));
        crate::log!(
            "auto-restart {attempt}/{} in {:?}: {reason}",
            self.0.timing.max_restarts,
            backoff
        );
        self.update(s, State::Starting, events);

        let generation = s.generation;
        let this = self.clone();
        std::thread::spawn(move || {
            std::thread::sleep(backoff);
            this.restart_after_backoff(generation);
        });
    }

    fn restart_after_backoff(&self, generation: u64) {
        let mut events = Vec::new();
        {
            let _ops = self.ops();
            {
                let mut s = self.shared();
                // Stop, start or force restart got here first.
                if s.closed
                    || s.generation != generation
                    || s.pid.is_some()
                    || !matches!(s.state, State::Starting)
                {
                    return;
                }
                s.state = State::Stopped;
            }
            if let Err(message) = self.start_inner(&mut events) {
                let mut s = self.shared();
                self.update(
                    &mut s,
                    State::Failed {
                        message: format!("Auto-restart failed: {message}"),
                    },
                    &mut events,
                );
            }
        }
        self.emit(events);
    }

    // --- health ------------------------------------------------------------

    fn health_loop(&self, generation: u64) {
        loop {
            let (state, host, port, pid) = {
                let mut s = self.shared();
                if s.generation != generation || s.pid.is_none() {
                    return;
                }
                let mut events = Vec::new();
                self.consume_notice(&mut s, &mut events);
                let view = (
                    s.state.clone(),
                    connectable_host(&s.bind_address),
                    s.port,
                    s.pid,
                );
                drop(s);
                self.emit(events);
                view
            };

            if matches!(state, State::Starting) || state.is_running_like() {
                let probe = net::probe_health(&host, port);
                let mut events = Vec::new();
                {
                    let mut s = self.shared();
                    // The child may have exited or been replaced meanwhile.
                    if s.generation != generation || s.pid != pid {
                        return;
                    }
                    match s.state.clone() {
                        State::Starting if probe.ok => self.mark_healthy(&mut s, &mut events),
                        State::Running { pid } | State::Unresponsive { pid } => {
                            if probe.ok {
                                self.mark_healthy(&mut s, &mut events);
                            } else {
                                s.failures += 1;
                                crate::log!(
                                    "health probe failed url={} latency_ms={} status={:?} error={:?} failures={}",
                                    probe.url, probe.latency_ms, probe.status, probe.error, s.failures
                                );
                                if s.failures >= self.0.timing.max_health_failures
                                    && matches!(s.state, State::Running { .. })
                                {
                                    self.update(&mut s, State::Unresponsive { pid }, &mut events);
                                }
                            }
                        }
                        _ => {}
                    }
                }
                self.emit(events);
            }

            let interval = if matches!(state, State::Starting) {
                self.0.timing.starting_interval
            } else {
                self.0.timing.health_interval
            };
            let s = self.shared();
            let (s, _) = self
                .0
                .changed
                .wait_timeout_while(s, interval, |s| {
                    s.generation == generation && s.pid.is_some()
                })
                .unwrap_or_else(|e| e.into_inner());
            if s.generation != generation || s.pid.is_none() {
                return;
            }
        }
    }

    fn mark_healthy(&self, s: &mut Shared, events: &mut Vec<Event>) {
        s.failures = 0;
        s.budget.record_healthy(Instant::now());
        if let (State::Starting | State::Unresponsive { .. }, Some(pid)) = (&s.state, s.pid) {
            self.update(s, State::Running { pid }, events);
        }
    }

    /// The server limits itself to this machine when the saved address
    /// would be open to the network without an API key, and leaves a note.
    fn consume_notice(&self, s: &mut Shared, events: &mut Vec<Event>) {
        let Some(path) = &s.notice else { return };
        let Ok(text) = fs::read_to_string(path) else {
            return;
        };
        let _ = fs::remove_file(path);
        s.notice = None;
        s.bind_address = LOOPBACK.to_owned();
        events.push(Event::State(self.snapshot_of(s)));
        events.push(Event::StartupNotice(text.trim().to_owned()));
    }

    // --- helpers -----------------------------------------------------------

    /// Wait until the child of `generation` is gone. True when it is.
    fn wait_exit(&self, generation: u64, timeout: Duration) -> bool {
        let s = self.shared();
        let (s, _) = self
            .0
            .changed
            .wait_timeout_while(s, timeout, |s| {
                s.generation == generation && s.pid.is_some()
            })
            .unwrap_or_else(|e| e.into_inner());
        s.generation != generation || s.pid.is_none()
    }

    fn update(&self, s: &mut Shared, next: State, events: &mut Vec<Event>) {
        if s.state == next {
            return;
        }
        s.state = next;
        events.push(Event::State(self.snapshot_of(s)));
    }

    fn snapshot_of(&self, s: &Shared) -> Snapshot {
        Snapshot {
            state: s.state.clone(),
            bind_address: s.bind_address.clone(),
            host: connectable_host(&s.bind_address),
            port: s.port,
            pid: s.pid,
            base_path: self.0.base_path.clone(),
            log_path: self.0.paths.server_log(),
        }
    }

    fn emit(&self, events: Vec<Event>) {
        for event in events {
            (self.0.sink)(event);
        }
    }

    fn shared(&self) -> MutexGuard<'_, Shared> {
        self.0.shared.lock().unwrap_or_else(|e| e.into_inner())
    }

    fn ops(&self) -> MutexGuard<'_, ()> {
        self.0.ops.lock().unwrap_or_else(|e| e.into_inner())
    }
}

fn describe_exit(status: ExitStatus) -> String {
    if let Some(code) = status.code() {
        return format!("code {code}");
    }
    #[cfg(unix)]
    {
        use std::os::unix::process::ExitStatusExt;
        if let Some(signal) = status.signal() {
            return format!("signal {signal}");
        }
    }
    "unknown status".into()
}

#[cfg(unix)]
mod sys {
    pub fn terminate(pid: i32) {
        unsafe {
            libc::kill(pid, libc::SIGTERM);
        }
    }

    pub fn kill(pid: i32) {
        unsafe {
            libc::kill(pid, libc::SIGKILL);
        }
    }

    pub fn alive(pid: i32) -> bool {
        unsafe { libc::kill(pid, 0) == 0 }
    }

    /// Give the child its input, output and error streams and nothing else.
    ///
    /// The server runs for days. Anything it inherits by accident stays
    /// open that long: a socket this program has since closed would keep
    /// its port taken. Files are opened close-on-exec, but macOS cannot
    /// create a socket that way in one step, so a socket made on another
    /// thread at the moment of the spawn slips through. Marking every
    /// descriptor in the child, just before it becomes the server, closes
    /// that gap.
    pub fn keep_only_stdio(command: &mut std::process::Command) {
        use std::os::unix::process::CommandExt;
        // Read before the fork: only fcntl, which is safe there, runs after.
        let limit = unsafe { libc::getdtablesize() }.clamp(256, 4096);
        unsafe {
            command.pre_exec(move || {
                for fd in 3..limit {
                    // EBADF for a number that is not open, which is fine.
                    libc::fcntl(fd, libc::F_SETFD, libc::FD_CLOEXEC);
                }
                Ok(())
            });
        }
    }
}

#[cfg(not(unix))]
mod sys {
    compile_error!(
        "server.rs stops the child with POSIX signals; Windows needs its own implementation here"
    );
}

#[cfg(all(test, unix))]
mod tests {
    use super::*;
    use std::net::TcpListener;
    use std::sync::mpsc;

    fn at(start: Instant, secs: u64) -> Instant {
        start + Duration::from_secs(secs)
    }

    #[test]
    fn budget_gives_three_restarts_then_none() {
        let t0 = Instant::now();
        let mut budget = AutoRestartBudget::new(3, Duration::from_secs(60));
        assert_eq!(budget.consume_restart(t0), Some(1));
        assert_eq!(budget.consume_restart(at(t0, 5)), Some(2));
        assert_eq!(budget.consume_restart(at(t0, 15)), Some(3));
        assert_eq!(budget.consume_restart(at(t0, 35)), None);
        budget.reset();
        assert_eq!(budget.consume_restart(at(t0, 36)), Some(1));
    }

    #[test]
    fn budget_resets_after_a_stable_minute() {
        let t0 = Instant::now();
        let mut budget = AutoRestartBudget::new(3, Duration::from_secs(60));
        assert_eq!(budget.consume_restart(t0), Some(1));
        assert_eq!(budget.consume_restart(at(t0, 5)), Some(2));
        // Healthy, but not for long enough: the count stands.
        budget.record_healthy(at(t0, 10));
        budget.record_healthy(at(t0, 40));
        assert_eq!(budget.consume_restart(at(t0, 41)), Some(3));
        // Healthy for over a minute: a later crash starts from one again.
        budget.record_healthy(at(t0, 50));
        budget.record_healthy(at(t0, 111));
        assert_eq!(budget.consume_restart(at(t0, 112)), Some(1));
        // Also when the crash itself is the first thing seen after the minute.
        budget.record_healthy(at(t0, 120));
        assert_eq!(budget.consume_restart(at(t0, 181)), Some(1));
    }

    // --- with a real child process -----------------------------------------

    const STUB: &str = concat!(env!("CARGO_MANIFEST_DIR"), "/scripts/dev_server.py");

    fn python() -> Option<PathBuf> {
        ["/usr/bin/python3", "/opt/homebrew/bin/python3", "/usr/local/bin/python3"]
            .iter()
            .map(PathBuf::from)
            .find(|p| crate::runtime::is_executable(p))
    }

    use crate::test_support::closed_port as free_port;

    struct Harness {
        _dir: tempfile::TempDir,
        supervisor: Supervisor,
        events: mpsc::Receiver<Event>,
        port: u16,
    }

    fn harness(script_args: Option<&str>) -> Option<Harness> {
        let python = python()?;
        let dir = tempfile::tempdir().unwrap();
        let paths = Paths::with_home(dir.path().to_path_buf());
        let (tx, events) = mpsc::channel();
        let tx = Mutex::new(tx);
        let port = free_port();
        let supervisor = Supervisor::new(Options {
            base_path: paths.default_base_path(),
            paths,
            runtime: Ok(PythonRuntime {
                executable: python,
                python_path: Vec::new(),
                python_home: None,
            }),
            bind_address: LOOPBACK.into(),
            port,
            env_host: None,
            env_port: None,
            dev_script: Some(script_args.unwrap_or(STUB).to_owned()),
            timing: Timing {
                health_interval: Duration::from_millis(100),
                starting_interval: Duration::from_millis(50),
                max_health_failures: 2,
                stop_grace: Duration::from_secs(5),
                kill_wait: Duration::from_secs(2),
                backoff_base: Duration::from_millis(100),
                max_restarts: 2,
                stable_threshold: Duration::from_secs(60),
            },
            sink: Arc::new(move |event| {
                let _ = tx.lock().unwrap().send(event);
            }),
        });
        Some(Harness {
            _dir: dir,
            supervisor,
            events,
            port,
        })
    }

    /// A test that fails must not leave its server running.
    impl Drop for Harness {
        fn drop(&mut self) {
            self.supervisor.reap_sync(Duration::from_secs(2));
        }
    }

    impl Harness {
        /// Wait for a state with this name; panics after 15 s.
        fn wait_for(&self, name: &str) -> Snapshot {
            self.wait_seeing(name).0
        }

        /// The same, with the names of the states reported on the way.
        fn wait_seeing(&self, name: &str) -> (Snapshot, Vec<&'static str>) {
            let deadline = Instant::now() + Duration::from_secs(15);
            let mut seen = Vec::new();
            while let Ok(event) = self
                .events
                .recv_timeout(deadline.saturating_duration_since(Instant::now()))
            {
                if let Event::State(snapshot) = event {
                    if snapshot.state.name() == name {
                        return (snapshot, seen.iter().map(State::name).collect());
                    }
                    seen.push(snapshot.state);
                }
            }
            panic!("never reached {name}; saw {seen:?}");
        }
    }

    #[test]
    fn starts_reports_running_and_stops() {
        let Some(h) = harness(None) else { return };
        assert_eq!(h.supervisor.start(), Ok(StartResult::Started));
        assert_eq!(h.supervisor.start(), Ok(StartResult::AlreadyRunning));
        let running = h.wait_for("running");
        let pid = running.pid.expect("a running server has a pid");
        assert_eq!(running.port, h.port);
        assert!(net::probe_health(LOOPBACK, h.port).ok);

        h.supervisor.stop();
        let snapshot = h.supervisor.snapshot();
        assert_eq!(snapshot.state, State::Stopped);
        assert_eq!(snapshot.pid, None);
        assert!(!sys::alive(pid));
        assert!(!net::port_in_use(LOOPBACK, h.port));
        // Stopping a stopped server does nothing.
        h.supervisor.stop();
        assert_eq!(h.supervisor.snapshot().state, State::Stopped);
    }

    #[test]
    fn a_killed_server_comes_back_and_reap_ends_it() {
        let Some(h) = harness(None) else { return };
        h.supervisor.start().unwrap();
        let first = h.wait_for("running").pid.unwrap();

        sys::kill(first);
        // Crash -> "starting" during the backoff -> a new process.
        h.wait_for("starting");
        let second = h.wait_for("running").pid.unwrap();
        assert_ne!(first, second);

        h.supervisor.reap_sync(Duration::from_secs(5));
        assert!(!sys::alive(second));
        // The exit was expected, so it is not restarted.
        h.wait_for("stopped");
        std::thread::sleep(Duration::from_millis(400));
        assert_eq!(h.supervisor.snapshot().state, State::Stopped);
    }

    #[test]
    fn a_server_that_keeps_dying_ends_as_failed() {
        // `python -c --host ...` is a syntax error: the child exits at once, every time.
        let Some(h) = harness(Some("-c")) else { return };
        assert_eq!(h.supervisor.start(), Ok(StartResult::Started));
        let failed = h.wait_for("failed");
        let message = failed.state.message().unwrap().to_owned();
        assert!(message.contains("during startup"), "{message}");
        assert!(message.contains("Auto-restart failed after 2 attempts"), "{message}");
        // A manual start is still possible afterwards.
        assert_eq!(h.supervisor.start(), Ok(StartResult::Started));
    }

    #[test]
    fn a_taken_port_is_a_conflict_not_a_spawn() {
        let Some(h) = harness(None) else { return };
        let _holder = TcpListener::bind(("127.0.0.1", h.port)).unwrap();
        let result = h.supervisor.start().unwrap();
        let StartResult::PortConflict(conflict) = result else {
            panic!("expected a port conflict, got {result:?}");
        };
        // The owner lookup gives up when the machine is busy; when it does
        // answer, it must name this process.
        assert!(conflict.pid.is_none_or(|pid| pid == std::process::id() as i32));
        assert!(!conflict.is_wardex);
        let snapshot = h.supervisor.snapshot();
        assert_eq!(snapshot.pid, None);
        assert_eq!(
            snapshot.state.message(),
            Some(format!("Port {} in use", h.port).as_str())
        );
    }

    #[test]
    fn a_hold_refuses_starts_until_released() {
        let Some(h) = harness(None) else { return };
        h.supervisor.hold("moving");
        assert_eq!(h.supervisor.start(), Err("moving".into()));
        assert_eq!(h.supervisor.force_restart(), Err("moving".into()));
        assert_eq!(h.supervisor.snapshot().pid, None);
        h.supervisor.release();
        assert_eq!(h.supervisor.start(), Ok(StartResult::Started));
        h.wait_for("running");
        h.supervisor.stop();
    }

    #[test]
    fn nothing_starts_after_the_final_stop() {
        let Some(h) = harness(None) else { return };
        h.supervisor.start().unwrap();
        let pid = h.wait_for("running").pid.unwrap();
        // A crash, then quitting while the restart is still counting down.
        sys::kill(pid);
        h.wait_for("starting");
        h.supervisor.reap_sync(Duration::from_secs(2));
        std::thread::sleep(Duration::from_millis(900));
        assert_eq!(h.supervisor.snapshot().pid, None);
        assert!(!net::port_in_use(LOOPBACK, h.port));
        assert!(h.supervisor.start().is_err());
        assert!(h.supervisor.force_restart().is_err());
        assert_eq!(h.supervisor.snapshot().pid, None);
    }

    #[test]
    fn the_server_inherits_no_open_sockets() {
        use std::os::fd::AsRawFd;
        let Some(h) = harness(None) else { return };
        // A listener the child would inherit: close-on-exec taken off, as
        // if the spawn had caught it half made.
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let held = listener.local_addr().unwrap().port();
        assert_eq!(unsafe { libc::fcntl(listener.as_raw_fd(), libc::F_SETFD, 0) }, 0);

        h.supervisor.start().unwrap();
        h.wait_for("running");
        drop(listener);
        // Had the server inherited it, the port would accept for as long as
        // the server lives. A short program started by another test at the
        // same moment may hold it for an instant, so allow a few seconds.
        let deadline = Instant::now() + Duration::from_secs(10);
        while net::port_in_use(LOOPBACK, held) && Instant::now() < deadline {
            std::thread::sleep(Duration::from_millis(100));
        }
        assert!(!net::port_in_use(LOOPBACK, held));
        h.supervisor.stop();
    }

    #[test]
    fn force_restart_replaces_the_process() {
        let Some(h) = harness(None) else { return };
        h.supervisor.start().unwrap();
        let first = h.wait_for("running").pid.unwrap();
        assert_eq!(h.supervisor.force_restart(), Ok(StartResult::Started));
        let (running, on_the_way) = h.wait_seeing("running");
        let second = running.pid.unwrap();
        assert_ne!(first, second);
        assert!(!sys::alive(first));
        // Never "stopped" in between: the window would jump to the status
        // page and back.
        assert_eq!(on_the_way, ["starting"]);
        h.supervisor.stop();
        assert_eq!(h.wait_for("stopped").pid, None);
    }

    #[test]
    fn settings_json_decides_the_port_and_bad_values_fail() {
        let Some(h) = harness(None) else { return };
        let base = h.supervisor.base_path().clone();
        fs::create_dir_all(&base).unwrap();

        let other = free_port();
        fs::write(
            crate::paths::settings_file(&base),
            format!(r#"{{"server": {{"host": "0.0.0.0", "port": {other}}}}}"#),
        )
        .unwrap();
        h.supervisor.start().unwrap();
        let running = h.wait_for("running");
        assert_eq!(running.port, other);
        assert_eq!(running.bind_address, "0.0.0.0");
        assert_eq!(running.host, LOOPBACK);
        h.supervisor.stop();

        fs::write(
            crate::paths::settings_file(&base),
            r#"{"server": {"port": 70000}}"#,
        )
        .unwrap();
        let err = h.supervisor.start().unwrap_err();
        assert!(err.contains("between 1 and 65535"), "{err}");
        assert_eq!(h.supervisor.snapshot().state.name(), "failed");

        fs::write(crate::paths::settings_file(&base), "not json").unwrap();
        let err = h.supervisor.start().unwrap_err();
        assert!(err.contains("Cannot read settings"), "{err}");
    }

    #[test]
    fn a_missing_runtime_fails_with_its_reason() {
        let dir = tempfile::tempdir().unwrap();
        let paths = Paths::with_home(dir.path().to_path_buf());
        let supervisor = Supervisor::new(Options {
            base_path: paths.default_base_path(),
            paths,
            runtime: Err("Python runtime not found. Tried: /x".into()),
            bind_address: LOOPBACK.into(),
            port: free_port(),
            env_host: None,
            env_port: None,
            dev_script: None,
            timing: Timing::default(),
            sink: Arc::new(|_| {}),
        });
        let err = supervisor.start().unwrap_err();
        assert!(err.contains("Python runtime not found"), "{err}");
        assert_eq!(supervisor.snapshot().state.message(), Some(err.as_str()));
    }
}
