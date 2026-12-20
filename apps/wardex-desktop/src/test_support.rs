//! Helpers shared by the tests.

use std::net::{SocketAddr, TcpStream};
use std::sync::atomic::{AtomicU32, Ordering};
use std::time::Duration;

/// A port nothing listens on, for a test to start a server on or to probe.
///
/// Asking the system for port 0 and closing it is not good enough: tests
/// run in parallel, and the system gives the same number to the next test
/// that asks. These come from below the range the system picks from, and
/// each is given out once per test run.
pub fn closed_port() -> u16 {
    const FIRST: u32 = 20_000;
    const COUNT: u32 = 10_000;
    static NEXT: AtomicU32 = AtomicU32::new(0);
    // Two test runs at the same time start in different places.
    let offset = std::process::id().wrapping_mul(97) % COUNT;
    for _ in 0..COUNT {
        let step = NEXT.fetch_add(1, Ordering::Relaxed);
        let port = (FIRST + (offset + step) % COUNT) as u16;
        // Checked by knocking, not by binding: a listener made here could be
        // inherited by a program another test starts at the same moment,
        // and the port would then stay taken.
        let address = SocketAddr::from(([127, 0, 0, 1], port));
        if TcpStream::connect_timeout(&address, Duration::from_millis(250)).is_err() {
            return port;
        }
    }
    panic!("no free port between {FIRST} and {}", FIRST + COUNT);
}

#[test]
fn closed_ports_are_never_repeated() {
    let ports: std::collections::BTreeSet<u16> = (0..50).map(|_| closed_port()).collect();
    assert_eq!(ports.len(), 50);
}
