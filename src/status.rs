//! Read-only status endpoint (`status_listen` in the config).
//!
//! * `GET /status`  JSON snapshot of everything the dashboard shows; the GUI
//!   uses it to monitor a miner running elsewhere (a headless Pi under
//!   systemd, for example).
//! * `GET /metrics` the same numbers in the Prometheus text format.
//! * `GET /health`  `200 ok` while the pool is reachable, plots are loaded and
//!   no drive is failing; `503` with the reason otherwise.
//!
//! Nothing secret is ever included: no passphrases, no extra headers, and the
//! pool URL is shown without credentials or query.  The server only reads.
//! It is a deliberately tiny HTTP/1.1 responder (one request per connection,
//! no keep-alive) so the miner needs no web framework.

use serde::Serialize;
use std::fmt::Write as _;
use std::io;
use std::sync::Arc;
use std::time::Duration;
use tokio::io::{AsyncReadExt, AsyncWriteExt};
use tokio::net::{TcpListener, TcpStream};

#[derive(Clone, Debug, Default, Serialize)]
pub struct Status {
    pub version: String,
    pub backend: String,
    pub uptime_secs: u64,
    pub pool: PoolStatus,
    pub block: BlockStatus,
    pub capacity: CapacityStatus,
    pub rounds: RoundStatus,
    pub submissions: SubmissionStatus,
    pub errors: ErrorStatus,
    pub drives: Vec<DriveStatus>,
    pub dirs: Vec<crate::miner::DirInfo>,
}

#[derive(Clone, Debug, Default, Serialize)]
pub struct PoolStatus {
    pub url: String,
    /// "waiting" (no answer yet), "connected" or "unreachable".
    pub state: String,
}

#[derive(Clone, Debug, Default, Serialize)]
pub struct BlockStatus {
    pub height: u64,
    pub scoop: u32,
    pub base_target: u64,
    /// The pool's target deadline in seconds; `null` for no limit.
    pub target_deadline: Option<u64>,
    /// Seconds since this block arrived.
    pub age_secs: Option<u64>,
    pub scanning: bool,
    pub drives_done: usize,
    pub drives_total: usize,
}

#[derive(Clone, Debug, Default, Serialize)]
pub struct CapacityStatus {
    pub plotted_nonces: u64,
    pub plotted_tib: f64,
    pub plot_files: usize,
    pub drives: usize,
    /// Plots that are unreadable right now and kept as placeholders.
    pub plots_unreadable: usize,
    pub accounts: Vec<AccountStatus>,
}

#[derive(Clone, Debug, Default, Serialize)]
pub struct AccountStatus {
    pub account_id: u64,
    pub plotted_tib: f64,
    /// Effective capacity inferred from this account's best deadlines over
    /// up to 360 blocks (what a pool can see); `null` until enough blocks.
    pub effective_tib: Option<f64>,
    pub effective_low_tib: Option<f64>,
    pub effective_high_tib: Option<f64>,
    /// The same from complete rounds only.
    pub complete_rounds_tib: Option<f64>,
    pub blocks: usize,
    pub blocks_without_result: u64,
    /// Best deadline found for the current block, in seconds.
    pub best_deadline: Option<u64>,
}

#[derive(Clone, Debug, Default, Serialize)]
pub struct RoundStatus {
    pub completed: u64,
    pub interrupted: u64,
    pub last_ms: Option<u64>,
    pub last_speed_mibs: Option<f64>,
    pub avg_ms: Option<f64>,
    pub max_ms: Option<u64>,
    /// Recent completed rounds, oldest first: [duration ms, MiB/s].
    pub history: Vec<(u64, f64)>,
}

#[derive(Clone, Debug, Default, Serialize)]
pub struct SubmissionStatus {
    pub total: u64,
    pub accepted: u64,
    pub failed: u64,
    pub last_accepted: Option<LastAccepted>,
}

#[derive(Clone, Debug, Default, Serialize)]
pub struct LastAccepted {
    pub account_id: u64,
    pub nonce: u64,
    pub deadline: u64,
    /// Unix time in seconds.
    pub at: u64,
}

#[derive(Clone, Debug, Default, Serialize)]
pub struct ErrorStatus {
    pub io: u64,
    pub network: u64,
}

#[derive(Clone, Debug, Default, Serialize)]
pub struct DriveStatus {
    pub id: String,
    /// "healthy", "warning" or "critical".
    pub status: String,
    pub reads: u64,
    pub failed_reads: u64,
    pub consecutive_errors: u32,
    pub last_round_ms: u64,
    pub last_speed_mibs: f64,
    pub slowest_round_ms: u64,
}

impl Status {
    /// Why the miner is not healthy, if it is not.
    pub fn problems(&self) -> Vec<String> {
        let mut out = Vec::new();
        if self.pool.state != "connected" {
            out.push(format!("pool {}", self.pool.state));
        }
        if self.capacity.plotted_nonces == 0 {
            out.push("no plots loaded".to_string());
        }
        for d in &self.drives {
            if d.status == "critical" {
                out.push(format!("drive {} critical", d.id));
            }
        }
        out
    }

    pub fn to_prometheus(&self) -> String {
        let mut o = String::new();
        let gauge = |o: &mut String, name: &str, help: &str| {
            let _ = writeln!(o, "# HELP signum_miner_{} {}", name, help);
            let _ = writeln!(o, "# TYPE signum_miner_{} gauge", name);
        };
        let counter_header = |o: &mut String, name: &str, help: &str| {
            let _ = writeln!(o, "# HELP signum_miner_{} {}", name, help);
            let _ = writeln!(o, "# TYPE signum_miner_{} counter", name);
        };

        gauge(&mut o, "info", "Build information.");
        let _ = writeln!(
            o,
            "signum_miner_info{{version=\"{}\",backend=\"{}\"}} 1",
            label(&self.version),
            label(&self.backend)
        );
        gauge(&mut o, "uptime_seconds", "Seconds since the miner started.");
        let _ = writeln!(o, "signum_miner_uptime_seconds {}", self.uptime_secs);
        gauge(&mut o, "pool_up", "1 while the pool answers.");
        let _ = writeln!(
            o,
            "signum_miner_pool_up {}",
            u8::from(self.pool.state == "connected")
        );
        gauge(&mut o, "block_height", "Height of the block being mined.");
        let _ = writeln!(o, "signum_miner_block_height {}", self.block.height);
        gauge(&mut o, "plotted_bytes", "Plotted space per account.");
        for a in &self.capacity.accounts {
            let _ = writeln!(
                o,
                "signum_miner_plotted_bytes{{account=\"{}\"}} {:.0}",
                a.account_id,
                a.plotted_tib * TIB
            );
        }
        gauge(
            &mut o,
            "effective_bytes",
            "Capacity inferred from the account's best deadlines (what a pool can see).",
        );
        for a in &self.capacity.accounts {
            if let Some(e) = a.effective_tib {
                let _ = writeln!(
                    o,
                    "signum_miner_effective_bytes{{account=\"{}\"}} {:.0}",
                    a.account_id,
                    e * TIB
                );
            }
        }
        gauge(
            &mut o,
            "best_deadline_seconds",
            "Best deadline of the current block.",
        );
        for a in &self.capacity.accounts {
            if let Some(d) = a.best_deadline {
                let _ = writeln!(
                    o,
                    "signum_miner_best_deadline_seconds{{account=\"{}\"}} {}",
                    a.account_id, d
                );
            }
        }
        gauge(&mut o, "plot_files", "Plot files loaded.");
        let _ = writeln!(o, "signum_miner_plot_files {}", self.capacity.plot_files);
        gauge(
            &mut o,
            "plots_unreadable",
            "Plot files unreadable right now (kept in the capacity).",
        );
        let _ = writeln!(
            o,
            "signum_miner_plots_unreadable {}",
            self.capacity.plots_unreadable
        );
        gauge(
            &mut o,
            "round_seconds",
            "Duration of the last completed round.",
        );
        if let Some(ms) = self.rounds.last_ms {
            let _ = writeln!(o, "signum_miner_round_seconds {:.3}", ms as f64 / 1000.0);
        }
        gauge(
            &mut o,
            "read_bytes_per_second",
            "Read speed of the last completed round.",
        );
        if let Some(s) = self.rounds.last_speed_mibs {
            let _ = writeln!(o, "signum_miner_read_bytes_per_second {:.0}", s * 1048576.0);
        }
        counter_header(&mut o, "rounds_total", "Rounds by outcome.");
        let _ = writeln!(
            o,
            "signum_miner_rounds_total{{outcome=\"completed\"}} {}",
            self.rounds.completed
        );
        let _ = writeln!(
            o,
            "signum_miner_rounds_total{{outcome=\"interrupted\"}} {}",
            self.rounds.interrupted
        );
        counter_header(
            &mut o,
            "submissions_total",
            "Deadline submissions by result.",
        );
        let _ = writeln!(
            o,
            "signum_miner_submissions_total{{result=\"accepted\"}} {}",
            self.submissions.accepted
        );
        let _ = writeln!(
            o,
            "signum_miner_submissions_total{{result=\"failed\"}} {}",
            self.submissions.failed
        );
        counter_header(&mut o, "errors_total", "Errors by kind.");
        let _ = writeln!(
            o,
            "signum_miner_errors_total{{kind=\"io\"}} {}",
            self.errors.io
        );
        let _ = writeln!(
            o,
            "signum_miner_errors_total{{kind=\"network\"}} {}",
            self.errors.network
        );
        gauge(
            &mut o,
            "drive_round_seconds",
            "Time each drive took for its share of the last round.",
        );
        for d in &self.drives {
            let _ = writeln!(
                o,
                "signum_miner_drive_round_seconds{{drive=\"{}\"}} {:.3}",
                label(&d.id),
                d.last_round_ms as f64 / 1000.0
            );
        }
        gauge(
            &mut o,
            "drive_healthy",
            "1 for a healthy drive, 0 for warning or critical.",
        );
        for d in &self.drives {
            let _ = writeln!(
                o,
                "signum_miner_drive_healthy{{drive=\"{}\"}} {}",
                label(&d.id),
                u8::from(d.status == "healthy")
            );
        }
        counter_header(&mut o, "drive_read_errors_total", "Failed reads per drive.");
        for d in &self.drives {
            let _ = writeln!(
                o,
                "signum_miner_drive_read_errors_total{{drive=\"{}\"}} {}",
                label(&d.id),
                d.failed_reads
            );
        }
        o
    }
}

const TIB: f64 = 1_099_511_627_776.0;

/// Escape a Prometheus label value.
fn label(v: &str) -> String {
    v.replace('\\', "\\\\")
        .replace('"', "\\\"")
        .replace('\n', "\\n")
}

pub type Snapshot = Arc<dyn Fn() -> Status + Send + Sync>;

/// Bind `addr` and serve until the process ends.  Errors are logged; the
/// miner keeps running without the endpoint.
pub async fn serve(addr: String, snapshot: Snapshot) {
    let listener = match TcpListener::bind(&addr).await {
        Ok(l) => l,
        Err(e) => {
            error!(
                "status endpoint: cannot listen on {} ({}); mining continues without it",
                addr, e
            );
            return;
        }
    };
    info!(
        "status endpoint on http://{}/status (also /metrics and /health)",
        listener.local_addr().map(|a| a.to_string()).unwrap_or(addr)
    );
    serve_listener(listener, snapshot).await
}

pub async fn serve_listener(listener: TcpListener, snapshot: Snapshot) {
    loop {
        let (sock, _) = match listener.accept().await {
            Ok(x) => x,
            Err(e) => {
                warn!("status endpoint: accept failed: {}", e);
                tokio::time::sleep(Duration::from_secs(1)).await;
                continue;
            }
        };
        let snapshot = snapshot.clone();
        tokio::spawn(async move {
            let _ = tokio::time::timeout(Duration::from_secs(10), handle(sock, snapshot)).await;
        });
    }
}

async fn handle(mut sock: TcpStream, snapshot: Snapshot) -> io::Result<()> {
    let mut buf = vec![0u8; 8192];
    let mut n = 0;
    while n < buf.len() {
        let r = sock.read(&mut buf[n..]).await?;
        if r == 0 {
            break;
        }
        n += r;
        if buf[..n].windows(4).any(|w| w == b"\r\n\r\n") {
            break;
        }
    }
    let request = String::from_utf8_lossy(&buf[..n]);
    let mut parts = request.lines().next().unwrap_or("").split_whitespace();
    let method = parts.next().unwrap_or("");
    let target = parts.next().unwrap_or("");
    let path = target.split('?').next().unwrap_or("");

    let (code, content_type, body) = if method != "GET" && method != "HEAD" {
        (405, "text/plain", "only GET is supported\n".to_string())
    } else {
        match path {
            "/status" | "/metrics" | "/health" => {
                // The snapshot takes the miner's (std) locks; keep that off
                // the async workers.
                let snap = snapshot.clone();
                let status = tokio::task::spawn_blocking(move || snap())
                    .await
                    .map_err(io::Error::other)?;
                match path {
                    "/status" => (
                        200,
                        "application/json",
                        serde_json::to_string_pretty(&status).map_err(io::Error::other)? + "\n",
                    ),
                    "/metrics" => (200, "text/plain; version=0.0.4", status.to_prometheus()),
                    _ => {
                        let problems = status.problems();
                        if problems.is_empty() {
                            (200, "text/plain", "ok\n".to_string())
                        } else {
                            (503, "text/plain", problems.join("\n") + "\n")
                        }
                    }
                }
            }
            "/" => (
                200,
                "text/plain",
                "signum-miner status endpoint: /status (JSON), /metrics (Prometheus), /health\n"
                    .to_string(),
            ),
            _ => (404, "text/plain", "not found\n".to_string()),
        }
    };
    let reason = match code {
        200 => "OK",
        404 => "Not Found",
        405 => "Method Not Allowed",
        _ => "Service Unavailable",
    };
    let head = format!(
        "HTTP/1.1 {} {}\r\nContent-Type: {}\r\nContent-Length: {}\r\nCache-Control: no-store\r\nAccess-Control-Allow-Origin: *\r\nConnection: close\r\n\r\n",
        code,
        reason,
        content_type,
        body.len()
    );
    sock.write_all(head.as_bytes()).await?;
    if method != "HEAD" {
        sock.write_all(body.as_bytes()).await?;
    }
    sock.shutdown().await
}

#[cfg(test)]
mod tests {
    use super::*;

    fn sample() -> Status {
        Status {
            version: "2.1.0".into(),
            backend: "NEON".into(),
            uptime_secs: 42,
            pool: PoolStatus {
                url: "https://pool.example.com/".into(),
                state: "connected".into(),
            },
            block: BlockStatus {
                height: 1_000_000,
                scoop: 77,
                ..Default::default()
            },
            capacity: CapacityStatus {
                plotted_nonces: 4096,
                plotted_tib: 0.0009765625,
                plot_files: 1,
                drives: 1,
                plots_unreadable: 0,
                accounts: vec![AccountStatus {
                    account_id: 7,
                    plotted_tib: 0.0009765625,
                    effective_tib: Some(0.0009),
                    best_deadline: Some(1234),
                    ..Default::default()
                }],
            },
            drives: vec![DriveStatus {
                id: "/dev/\"sda\"".into(),
                status: "healthy".into(),
                ..Default::default()
            }],
            ..Default::default()
        }
    }

    async fn get(addr: std::net::SocketAddr, path: &str) -> (u16, String) {
        let mut s = TcpStream::connect(addr).await.unwrap();
        s.write_all(format!("GET {} HTTP/1.1\r\nHost: x\r\n\r\n", path).as_bytes())
            .await
            .unwrap();
        let mut out = String::new();
        s.read_to_string(&mut out).await.unwrap();
        let code = out[9..12].parse().unwrap();
        let body = out.split("\r\n\r\n").nth(1).unwrap_or("").to_string();
        (code, body)
    }

    #[test]
    fn serves_status_metrics_and_health() {
        let rt = tokio::runtime::Runtime::new().unwrap();
        rt.block_on(async {
            let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
            let addr = listener.local_addr().unwrap();
            let healthy = Arc::new(std::sync::atomic::AtomicBool::new(true));
            let h = healthy.clone();
            let snapshot: Snapshot = Arc::new(move || {
                let mut s = sample();
                if !h.load(std::sync::atomic::Ordering::SeqCst) {
                    s.pool.state = "unreachable".into();
                }
                s
            });
            tokio::spawn(serve_listener(listener, snapshot));

            let (code, body) = get(addr, "/status?x=1").await;
            assert_eq!(code, 200);
            let v: serde_json::Value = serde_json::from_str(&body).unwrap();
            assert_eq!(v["block"]["height"], 1_000_000);
            assert_eq!(v["capacity"]["accounts"][0]["account_id"], 7);
            assert_eq!(v["capacity"]["accounts"][0]["best_deadline"], 1234);
            assert!(v["block"]["target_deadline"].is_null());

            let (code, body) = get(addr, "/metrics").await;
            assert_eq!(code, 200);
            assert!(
                body.contains("signum_miner_block_height 1000000"),
                "{}",
                body
            );
            assert!(body.contains("signum_miner_pool_up 1"));
            assert!(body.contains("signum_miner_effective_bytes{account=\"7\"} 989560465"));
            assert!(
                body.contains("drive=\"/dev/\\\"sda\\\"\""),
                "label escaping: {}",
                body
            );
            assert!(body.contains("signum_miner_info{version=\"2.1.0\",backend=\"NEON\"} 1"));

            assert_eq!(get(addr, "/health").await, (200, "ok\n".to_string()));
            healthy.store(false, std::sync::atomic::Ordering::SeqCst);
            let (code, body) = get(addr, "/health").await;
            assert_eq!(code, 503);
            assert!(body.contains("pool unreachable"));

            assert_eq!(get(addr, "/nope").await.0, 404);
        });
    }
}
