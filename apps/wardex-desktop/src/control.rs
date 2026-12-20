//! `wardex start|stop|restart|status` in a terminal reaches the running app
//! through a Unix socket (wardex/cli.py `_send_app_control`). One JSON line
//! in, one JSON line out:
//!
//!   {"command": "status"}
//!   {"ok": true, "status": "ok", "state": "running", "pid": 123,
//!    "host": "127.0.0.1", "port": 8000}

use std::fs;
use std::io::{self, Read, Write};
use std::os::unix::fs::PermissionsExt;
use std::os::unix::net::{UnixListener, UnixStream};
use std::path::{Path, PathBuf};
use std::sync::Arc;
use std::time::Duration;

use serde::Serialize;

use crate::config::{DEFAULT_PORT, LOOPBACK};
use crate::server::{Snapshot, StartResult, Supervisor};

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum Command {
    Start,
    Stop,
    Restart,
    Status,
}

impl Command {
    fn parse(name: &str) -> Option<Self> {
        match name {
            "start" => Some(Self::Start),
            "stop" => Some(Self::Stop),
            "restart" => Some(Self::Restart),
            "status" => Some(Self::Status),
            _ => None,
        }
    }
}

#[derive(Clone, Debug, PartialEq, Serialize)]
pub struct Response {
    pub ok: bool,
    pub status: String,
    pub state: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub pid: Option<i32>,
    pub host: String,
    pub port: u16,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub message: Option<String>,
}

impl Response {
    fn of(ok: bool, status: &str, snapshot: &Snapshot, message: Option<String>) -> Self {
        Self {
            ok,
            status: status.into(),
            state: snapshot.state.name().into(),
            pid: snapshot.pid,
            host: snapshot.host.clone(),
            port: snapshot.port,
            message,
        }
    }

    fn error(status: &str, message: String) -> Self {
        Self {
            ok: false,
            status: status.into(),
            state: "unknown".into(),
            pid: None,
            host: LOOPBACK.into(),
            port: DEFAULT_PORT,
            message: Some(message),
        }
    }
}

/// Run one command against the supervisor. `configured` is false until the
/// first-run setup has written settings.json.
pub fn run(supervisor: &Supervisor, configured: bool, command: Command) -> Response {
    if !configured {
        let mut response = Response::error(
            "unavailable",
            "Managed server is unavailable. Complete the Wardex first-run setup in the app.".into(),
        );
        response.state = "stopped".into();
        return response;
    }
    match command {
        Command::Status => Response::of(true, "ok", &supervisor.snapshot(), None),
        Command::Start => started(supervisor, supervisor.start()),
        Command::Stop => {
            supervisor.stop();
            Response::of(true, "stopped", &supervisor.snapshot(), Some("Wardex stopped".into()))
        }
        Command::Restart => {
            supervisor.stop();
            started(supervisor, supervisor.start())
        }
    }
}

fn started(supervisor: &Supervisor, result: Result<StartResult, String>) -> Response {
    let snapshot = supervisor.snapshot();
    match result {
        Ok(StartResult::Started) => Response::of(true, "starting", &snapshot, None),
        Ok(StartResult::AlreadyRunning) => Response::of(true, "running", &snapshot, None),
        Ok(StartResult::PortConflict(conflict)) => {
            let pid = conflict
                .pid
                .map(|p| p.to_string())
                .unwrap_or_else(|| "unknown".into());
            Response::of(
                false,
                "port_conflict",
                &snapshot,
                Some(format!("Port {} is in use by PID {pid}.", snapshot.port)),
            )
        }
        Err(message) => Response::of(false, "error", &snapshot, Some(message)),
    }
}

pub type Handler = Arc<dyn Fn(Command) -> Response + Send + Sync>;

pub struct ControlServer {
    socket: PathBuf,
}

impl ControlServer {
    /// Listen on `socket`, replacing a stale file from an earlier run. The
    /// socket and its folder are readable by the owner only.
    pub fn start(socket: &Path, handler: Handler) -> io::Result<Self> {
        if let Some(dir) = socket.parent() {
            fs::create_dir_all(dir)?;
            let _ = fs::set_permissions(dir, fs::Permissions::from_mode(0o700));
        }
        let _ = fs::remove_file(socket);
        let listener = UnixListener::bind(socket)?;
        fs::set_permissions(socket, fs::Permissions::from_mode(0o600))?;

        std::thread::spawn(move || {
            for stream in listener.incoming() {
                let Ok(stream) = stream else {
                    std::thread::sleep(Duration::from_millis(50));
                    continue;
                };
                // One thread per request: `stop` can take ten seconds and
                // must not hold up a `status` from another terminal.
                let handler = handler.clone();
                std::thread::spawn(move || serve(stream, &handler));
            }
        });
        Ok(Self {
            socket: socket.to_path_buf(),
        })
    }
}

impl Drop for ControlServer {
    fn drop(&mut self) {
        let _ = fs::remove_file(&self.socket);
    }
}

fn serve(mut stream: UnixStream, handler: &Handler) {
    let _ = stream.set_read_timeout(Some(Duration::from_secs(5)));
    let response = match read_line(&mut stream) {
        Ok(line) => respond(&line, handler),
        Err(err) => Response::error("error", format!("Invalid request: {err}")),
    };
    let mut out = serde_json::to_vec(&response).unwrap_or_default();
    out.push(b'\n');
    let _ = stream.write_all(&out);
}

fn respond(line: &[u8], handler: &Handler) -> Response {
    let request: serde_json::Value = match serde_json::from_slice(line) {
        Ok(value) => value,
        Err(err) => return Response::error("error", format!("Invalid request: {err}")),
    };
    let Some(name) = request.get("command").and_then(|c| c.as_str()) else {
        return Response::error("error", "Invalid request: no command".into());
    };
    match Command::parse(name) {
        Some(command) => handler(command),
        None => Response::error("error", format!("Unknown command: {name}")),
    }
}

/// Read up to the first newline, 64 KiB at most.
fn read_line(stream: &mut UnixStream) -> io::Result<Vec<u8>> {
    let mut out = Vec::new();
    let mut buf = [0u8; 4096];
    loop {
        let n = stream.read(&mut buf)?;
        if n == 0 {
            break;
        }
        if let Some(newline) = buf[..n].iter().position(|b| *b == b'\n') {
            out.extend_from_slice(&buf[..newline]);
            break;
        }
        out.extend_from_slice(&buf[..n]);
        if out.len() > 65_536 {
            return Err(io::Error::new(io::ErrorKind::InvalidData, "request too long"));
        }
    }
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::sync::Mutex;

    fn ask(socket: &Path, line: &str) -> serde_json::Value {
        let mut stream = UnixStream::connect(socket).unwrap();
        stream.write_all(line.as_bytes()).unwrap();
        let mut reply = String::new();
        stream.read_to_string(&mut reply).unwrap();
        assert!(reply.ends_with('\n'), "{reply:?}");
        serde_json::from_str(&reply).unwrap()
    }

    #[test]
    fn answers_one_json_line_per_request() {
        let dir = tempfile::tempdir().unwrap();
        let socket = dir.path().join("ctl/control.sock");
        let seen = Arc::new(Mutex::new(Vec::new()));
        let log = seen.clone();
        let server = ControlServer::start(
            &socket,
            Arc::new(move |command| {
                log.lock().unwrap().push(command);
                Response {
                    ok: true,
                    status: "ok".into(),
                    state: "running".into(),
                    pid: Some(77),
                    host: LOOPBACK.into(),
                    port: 8123,
                    message: None,
                }
            }),
        )
        .unwrap();

        let mode = |p: &Path| fs::metadata(p).unwrap().permissions().mode() & 0o777;
        assert_eq!(mode(&socket), 0o600);
        assert_eq!(mode(socket.parent().unwrap()), 0o700);

        let reply = ask(&socket, "{\"command\": \"status\"}\n");
        assert_eq!(reply["ok"], true);
        assert_eq!(reply["state"], "running");
        assert_eq!(reply["pid"], 77);
        assert_eq!(reply["port"], 8123);
        // An absent message is left out, as the CLI expects.
        assert!(reply.get("message").is_none());
        ask(&socket, "{\"command\": \"restart\"}\n");
        assert_eq!(*seen.lock().unwrap(), [Command::Status, Command::Restart]);

        let reply = ask(&socket, "{\"command\": \"explode\"}\n");
        assert_eq!(reply["ok"], false);
        assert_eq!(reply["message"], "Unknown command: explode");
        let reply = ask(&socket, "not json\n");
        assert_eq!(reply["ok"], false);
        assert_eq!(reply["status"], "error");
        assert_eq!(seen.lock().unwrap().len(), 2);

        drop(server);
        assert!(!socket.exists());
    }

    #[test]
    fn a_stale_socket_file_is_replaced() {
        let dir = tempfile::tempdir().unwrap();
        let socket = dir.path().join("control.sock");
        fs::write(&socket, "stale").unwrap();
        let _server = ControlServer::start(
            &socket,
            Arc::new(|_| Response::error("error", "unused".into())),
        )
        .unwrap();
        assert!(UnixStream::connect(&socket).is_ok());
    }
}
