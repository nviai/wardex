//! Probes against the local server: is the port taken, who holds it, and
//! does `/health` answer.

use std::net::{IpAddr, SocketAddr, TcpStream};
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

use crate::config::http_url;

const HEALTH_TIMEOUT: Duration = Duration::from_secs(5);

#[derive(Clone, Debug, PartialEq)]
pub struct HealthProbe {
    pub ok: bool,
    pub url: String,
    pub latency_ms: u128,
    pub status: Option<u16>,
    pub error: Option<String>,
}

fn agent(timeout: Duration) -> ureq::Agent {
    // No proxy: these requests never leave the machine.
    ureq::AgentBuilder::new()
        .timeout(timeout)
        .try_proxy_from_env(false)
        .build()
}

pub fn probe_health(host: &str, port: u16) -> HealthProbe {
    probe_health_within(host, port, HEALTH_TIMEOUT)
}

fn probe_health_within(host: &str, port: u16, timeout: Duration) -> HealthProbe {
    let url = http_url(host, port, "/health");
    let started = Instant::now();
    let (status, error) = match agent(timeout).get(&url).call() {
        Ok(response) => (Some(response.status()), None),
        Err(ureq::Error::Status(code, _)) => (Some(code), None),
        Err(err) => (None, Some(err.to_string())),
    };
    HealthProbe {
        ok: status == Some(200),
        url,
        latency_ms: started.elapsed().as_millis(),
        status,
        error,
    }
}

/// True when something accepts connections on `host:port`. A host that is
/// not an IP literal counts as free, as it did in the Swift app: the bind
/// address is normalized to one before this is called.
pub fn port_in_use(host: &str, port: u16) -> bool {
    let Ok(ip) = host.parse::<IpAddr>() else {
        return false;
    };
    TcpStream::connect_timeout(&SocketAddr::new(ip, port), Duration::from_secs(1)).is_ok()
}

/// The PID listening on `port`, from `lsof`. `None` when lsof is missing,
/// slow, or prints nothing usable.
#[cfg(unix)]
pub fn find_owner_pid(port: u16) -> Option<i32> {
    let mut child = Command::new("/usr/sbin/lsof")
        // -n -P: numbers only, no host or service name lookups.
        .args(["-nP", "-t", &format!("-iTCP:{port}"), "-sTCP:LISTEN"])
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .ok()?;
    let deadline = Instant::now() + Duration::from_secs(2);
    loop {
        match child.try_wait() {
            Ok(Some(_)) => break,
            Ok(None) if Instant::now() < deadline => std::thread::sleep(Duration::from_millis(50)),
            _ => {
                let _ = child.kill();
                let _ = child.wait();
                return None;
            }
        }
    }
    let output = child.wait_with_output().ok()?;
    String::from_utf8_lossy(&output.stdout)
        .lines()
        .next()?
        .trim()
        .parse()
        .ok()
}

#[cfg(not(unix))]
pub fn find_owner_pid(_port: u16) -> Option<i32> {
    None
}

/// True when the program on the port answers `/health` like a Wardex server.
///
/// Asked while the user waits for "Start" to answer, so it gives up sooner
/// than a health check of our own server: a program that accepts the
/// connection and then says nothing is not a Wardex server.
pub fn is_wardex_on_port(host: &str, port: u16) -> bool {
    probe_health_within(host, port, Duration::from_secs(2)).ok
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::{Read, Write};
    use std::net::TcpListener;

    /// Answers every request with `status` until the listener is dropped.
    fn serve(status: &'static str) -> (u16, std::thread::JoinHandle<()>) {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        let handle = std::thread::spawn(move || {
            for stream in listener.incoming().take(2) {
                let Ok(mut stream) = stream else { break };
                let mut buf = [0u8; 1024];
                let _ = stream.read(&mut buf);
                let _ = write!(
                    stream,
                    "HTTP/1.1 {status}\r\nContent-Length: 2\r\nConnection: close\r\n\r\nok"
                );
            }
        });
        (port, handle)
    }

    #[test]
    fn health_is_ok_only_on_200() {
        let (port, _handle) = serve("200 OK");
        assert!(port_in_use("127.0.0.1", port));
        let probe = probe_health("127.0.0.1", port);
        assert!(probe.ok, "{probe:?}");
        assert_eq!(probe.status, Some(200));

        let (port, _handle) = serve("503 Service Unavailable");
        let probe = probe_health("127.0.0.1", port);
        assert!(!probe.ok);
        assert_eq!(probe.status, Some(503));
    }

    #[test]
    fn a_closed_port_is_free_and_unhealthy() {
        let port = crate::test_support::closed_port();
        assert!(!port_in_use("127.0.0.1", port));
        assert!(!port_in_use("not-an-ip", port));
        let probe = probe_health("127.0.0.1", port);
        assert!(!probe.ok);
        assert_eq!(probe.status, None);
        assert!(probe.error.is_some());
    }

    #[cfg(unix)]
    #[test]
    fn finds_the_listening_pid() {
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let port = listener.local_addr().unwrap().port();
        // lsof is cut off after two seconds, which a busy machine can
        // exceed; a second try is allowed, a wrong answer is not.
        let owner = find_owner_pid(port).or_else(|| find_owner_pid(port));
        assert_eq!(owner, Some(std::process::id() as i32));
    }
}
