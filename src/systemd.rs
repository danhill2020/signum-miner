//! systemd integration without extra dependencies: `sd_notify` over the
//! datagram socket in `$NOTIFY_SOCKET`.
//!
//! With `Type=notify` and `WatchdogSec=` in the unit (see
//! `contrib/signum-miner.service`), systemd knows when the miner is ready,
//! shows the current block and capacity in `systemctl status`, and restarts
//! a miner that stops making progress: the watchdog is fed from the
//! mining-info loop, after it has taken the miner's state lock, so a
//! deadlock or a stuck runtime stops the pings.
//!
//! Everything here is a no-op when the miner does not run under systemd.

use std::time::{Duration, Instant};

#[cfg(target_os = "linux")]
fn send(message: &str) -> bool {
    use std::os::unix::net::UnixDatagram;
    let Some(path) = std::env::var_os("NOTIFY_SOCKET") else {
        return false;
    };
    let Ok(sock) = UnixDatagram::unbound() else {
        return false;
    };
    let bytes = path.as_encoded_bytes();
    if let Some(name) = bytes.strip_prefix(b"@") {
        // Abstract socket namespace.
        use std::os::linux::net::SocketAddrExt;
        match std::os::unix::net::SocketAddr::from_abstract_name(name) {
            Ok(addr) => sock.send_to_addr(message.as_bytes(), &addr).is_ok(),
            Err(_) => false,
        }
    } else {
        sock.send_to(message.as_bytes(), &path).is_ok()
    }
}

#[cfg(not(target_os = "linux"))]
fn send(_message: &str) -> bool {
    false
}

/// Tell systemd the miner is up.
pub fn ready() {
    send("READY=1");
}

/// Tell systemd the miner is shutting down.
pub fn stopping() {
    send("STOPPING=1");
}

/// One-line status for `systemctl status`.
pub fn status(text: &str) {
    send(&format!("STATUS={}", text.replace('\n', " ")));
}

/// Watchdog interval requested by the unit, if any.
pub fn watchdog_interval() -> Option<Duration> {
    if let Ok(pid) = std::env::var("WATCHDOG_PID") {
        if pid.trim() != std::process::id().to_string() {
            return None;
        }
    }
    let usec: u64 = std::env::var("WATCHDOG_USEC").ok()?.trim().parse().ok()?;
    (usec > 0).then(|| Duration::from_micros(usec))
}

/// Feeds the watchdog at most every half interval.
pub struct Watchdog {
    every: Option<Duration>,
    last: Option<Instant>,
}

impl Watchdog {
    pub fn from_env() -> Self {
        Self {
            every: watchdog_interval().map(|d| d / 2),
            last: None,
        }
    }

    pub fn enabled(&self) -> bool {
        self.every.is_some()
    }

    /// Call whenever the miner made progress; sends `WATCHDOG=1` when due.
    pub fn feed(&mut self) {
        let Some(every) = self.every else { return };
        let due = match self.last {
            None => true,
            Some(t) => t.elapsed() >= every,
        };
        if due {
            send("WATCHDOG=1");
            self.last = Some(Instant::now());
        }
    }
}

#[cfg(all(test, target_os = "linux"))]
mod tests {
    use super::*;
    use std::os::unix::net::UnixDatagram;

    // Environment variables are process-wide, so everything runs in one test.
    #[test]
    fn notifications_reach_the_socket_and_watchdog_is_rate_limited() {
        let dir = std::env::temp_dir().join(format!("signum-notify-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let path = dir.join("notify.sock");
        let _ = std::fs::remove_file(&path);
        let server = UnixDatagram::bind(&path).unwrap();
        server
            .set_read_timeout(Some(Duration::from_secs(2)))
            .unwrap();
        let mut buf = [0u8; 256];

        std::env::set_var("NOTIFY_SOCKET", &path);
        ready();
        let n = server.recv(&mut buf).unwrap();
        assert_eq!(&buf[..n], b"READY=1");
        status("height 5\ncapacity 1 TiB");
        let n = server.recv(&mut buf).unwrap();
        assert_eq!(&buf[..n], b"STATUS=height 5 capacity 1 TiB");

        std::env::set_var("WATCHDOG_USEC", "60000000");
        std::env::set_var("WATCHDOG_PID", std::process::id().to_string());
        let mut wd = Watchdog::from_env();
        assert!(wd.enabled());
        wd.feed();
        let n = server.recv(&mut buf).unwrap();
        assert_eq!(&buf[..n], b"WATCHDOG=1");
        // A second feed right away is not sent (30 s minimum gap).
        server.set_nonblocking(true).unwrap();
        wd.feed();
        assert!(server.recv(&mut buf).is_err());

        std::env::set_var("WATCHDOG_PID", "1");
        assert!(
            !Watchdog::from_env().enabled(),
            "watchdog meant for another process"
        );

        std::env::remove_var("NOTIFY_SOCKET");
        std::env::remove_var("WATCHDOG_USEC");
        std::env::remove_var("WATCHDOG_PID");
        assert!(!send("READY=1"));
        std::fs::remove_dir_all(&dir).ok();
    }
}
