//! The only module that talks to Herdr: the CLI (HERDR_BIN_PATH) for ordinary calls, the socket for the two things
//! the 0.9.1 CLI does not wrap (agent.view.set/clear) and for event subscriptions. Every method is a thin wrapper over
//! a documented 0.9.1 command, as in handoffs/herdr.py.
use crate::error::{Error, Result};
use crate::util::{cut, dumps, g, loads};
use crate::SOURCE;
use serde_json::{json, Value};
use std::io::{Read, Write};
use std::os::unix::net::UnixStream;
use std::process::{Command, Stdio};
use std::sync::mpsc;
use std::time::{Duration, Instant};

/// Codes that prove the target does not exist. Anything else, including a timeout, is "unknown".
pub const GONE_CODES: [&str; 7] = [
    "agent_not_found",
    "agent_pane_not_found",
    "agent_name_not_found",
    "pane_not_found",
    "tab_not_found",
    "target_pane_not_found",
    "not_found",
];

fn error_code(text: &str) -> Option<String> {
    let v = loads(text)?;
    match g(&v, "error") {
        Value::Object(e) => e.get("code").and_then(|c| c.as_str()).map(String::from),
        _ => None,
    }
}

/// Result of an identity read: "live" (agent is the record), "gone" (Herdr says it does not exist) or "unknown".
#[derive(Clone, Debug)]
pub struct Lookup {
    pub state: &'static str,
    pub agent: Value,
    pub error: Option<String>,
}

impl Lookup {
    pub fn live(agent: Value) -> Lookup {
        Lookup { state: "live", agent, error: None }
    }
    pub fn is_live(&self) -> bool {
        self.state == "live"
    }
    pub fn err_text(&self) -> String {
        self.error.clone().unwrap_or_else(|| "None".into())
    }
}

/// Output of a finished process.
pub struct Out {
    pub code: i32,
    pub stdout: String,
    pub stderr: String,
}

/// subprocess.run(argv, capture_output=True, text=True, timeout=t): Err(text) on spawn failure or timeout.
pub fn run_capture(argv: &[String], timeout: f64, stdin: Option<&str>) -> std::result::Result<Out, String> {
    use std::os::unix::process::CommandExt;
    let mut cmd = Command::new(&argv[0]);
    cmd.process_group(0) // its own group: a timeout kills it and anything it started that holds our pipes
        .args(&argv[1..])
        .stdin(if stdin.is_some() { Stdio::piped() } else { Stdio::null() })
        .stdout(Stdio::piped())
        .stderr(Stdio::piped());
    let mut child = cmd.spawn().map_err(|e| format!("[Errno {}] {}: {}", e.raw_os_error().unwrap_or(0), e, argv[0]))?;
    if let Some(t) = stdin {
        if let Some(mut si) = child.stdin.take() {
            let t = t.to_string();
            std::thread::spawn(move || {
                let _ = si.write_all(t.as_bytes());
            });
        }
    }
    let pid = child.id() as i32;
    let (tx, rx) = mpsc::channel();
    std::thread::spawn(move || {
        let _ = tx.send(child.wait_with_output());
    });
    let res = match rx.recv_timeout(Duration::from_secs_f64(crate::util::finite_secs(timeout, 0.001))) {
        Ok(r) => r,
        Err(_) => {
            unsafe {
                libc::kill(-pid, libc::SIGKILL); // the group (pid == pgid; the child is not reaped before recv)
            }
            let _ = rx.recv_timeout(Duration::from_secs(2)); // never block on pipes held by an escaped process
            return Err(format!(
                "Command '{}' timed out after {} seconds",
                dumps(&json!(argv)),
                crate::util::pyfloat(timeout)
            ));
        }
    };
    let o = res.map_err(|e| e.to_string())?;
    use std::os::unix::process::ExitStatusExt;
    let code = o.status.code().unwrap_or_else(|| -o.status.signal().unwrap_or(1));
    Ok(Out {
        code,
        stdout: String::from_utf8_lossy(&o.stdout).into_owned(),
        stderr: String::from_utf8_lossy(&o.stderr).into_owned(),
    })
}

pub struct Herdr {
    pub bin: String,
    pub socket_path: Option<String>,
}

fn env(k: &str) -> Option<String> {
    std::env::var(k).ok().filter(|v| !v.is_empty())
}

fn result_of(r: &Value) -> &Value {
    g(r, "result")
}

impl Herdr {
    pub fn new() -> Herdr {
        Herdr { bin: env("HERDR_BIN_PATH").unwrap_or_else(|| "herdr".into()), socket_path: env("HERDR_SOCKET_PATH") }
    }

    // ---- CLI -------------------------------------------------------------------------------------------------

    /// Run `herdr ARGS`; parsed JSON, or the raw text as a JSON string. Server errors are JSON on stderr, exit 1.
    pub fn run_t(&self, args: &[String], timeout: f64, check: bool) -> Result<Option<Value>> {
        let mut argv = vec![self.bin.clone()];
        argv.extend(args.iter().cloned());
        let p = run_capture(&argv, timeout, None)
            .map_err(|e| Error::Herdr { msg: format!("herdr {}: {e}", args.join(" ")), code: None })?;
        if p.code != 0 {
            if check {
                let raw = if !p.stderr.is_empty() {
                    p.stderr.clone()
                } else if !p.stdout.is_empty() {
                    p.stdout.clone()
                } else {
                    format!("exit {}", p.code)
                };
                let text = raw.trim();
                return Err(Error::Herdr { msg: cut(text, 400), code: error_code(text) });
            }
            return Ok(None);
        }
        let out = p.stdout.trim();
        if out.is_empty() {
            return Ok(Some(json!({})));
        }
        Ok(Some(loads(out).unwrap_or_else(|| Value::String(out.to_string()))))
    }

    pub fn run(&self, args: &[&str]) -> Result<Option<Value>> {
        self.run_t(&args.iter().map(|s| s.to_string()).collect::<Vec<_>>(), 15.0, true)
    }

    pub fn run_nocheck(&self, args: Vec<String>) -> Result<Option<Value>> {
        self.run_t(&args, 15.0, false)
    }

    pub fn agents(&self) -> Result<Vec<Value>> {
        let r = self.run(&["agent", "list"])?.unwrap_or(Value::Null);
        Ok(g(result_of(&r), "agents").as_array().cloned().unwrap_or_default())
    }

    /// agent list for a destructive reconciliation (startup prune): only a well-formed answer counts.
    pub fn agents_strict(&self) -> Result<Vec<Value>> {
        let r = self.run(&["agent", "list"])?.unwrap_or(Value::Null);
        match r.get("result").and_then(|res| res.get("agents")).and_then(|a| a.as_array()) {
            // every row must name its pane (M12)
            Some(a)
                if a.iter().all(|x| {
                    x.is_object() && x["pane_id"].as_str().is_some_and(|p| !p.is_empty() && p == p.trim())
                }) =>
            {
                Ok(a.clone())
            }
            _ => Err(Error::Herdr { msg: "agent list: malformed answer".into(), code: None }),
        }
    }

    /// agent get, three-valued. Only a not-found code from the server means gone.
    pub fn lookup(&self, target: &str) -> Lookup {
        match self.run(&["agent", "get", target]) {
            Err(Error::Herdr { msg, code }) => Lookup {
                state: if code.as_deref().map(|c| GONE_CODES.contains(&c)).unwrap_or(false) {
                    "gone"
                } else {
                    "unknown"
                },
                agent: Value::Null,
                error: Some(msg),
            },
            Err(e) => Lookup { state: "unknown", agent: Value::Null, error: Some(e.to_string()) },
            Ok(r) => {
                let r = r.unwrap_or(Value::Null);
                let res = result_of(&r);
                let a = if crate::util::truthy(g(res, "agent")) {
                    g(res, "agent").clone()
                } else if crate::util::truthy(g(res, "pane_id")) {
                    res.clone()
                } else {
                    Value::Null
                };
                if crate::util::truthy(&a) {
                    Lookup::live(a)
                } else {
                    Lookup {
                        state: "unknown",
                        agent: Value::Null,
                        error: Some("agent get: no agent record in the reply".into()),
                    }
                }
            }
        }
    }

    /// agent get; None when the agent is not live or Herdr cannot say.
    pub fn agent(&self, target: &str) -> Option<Value> {
        let l = self.lookup(target);
        if crate::util::truthy(&l.agent) {
            Some(l.agent)
        } else {
            None
        }
    }

    pub fn tab_get(&self, tab: &str) -> Lookup {
        match self.run(&["tab", "get", tab]) {
            Err(Error::Herdr { msg, code }) => Lookup {
                state: if code.as_deref().map(|c| GONE_CODES.contains(&c)).unwrap_or(false) {
                    "gone"
                } else {
                    "unknown"
                },
                agent: Value::Null,
                error: Some(msg),
            },
            Err(e) => Lookup { state: "unknown", agent: Value::Null, error: Some(e.to_string()) },
            Ok(r) => {
                let r = r.unwrap_or(Value::Null);
                let res = result_of(&r);
                let t = if crate::util::truthy(g(res, "tab")) {
                    g(res, "tab").clone()
                } else if crate::util::truthy(g(res, "tab_id")) {
                    res.clone()
                } else {
                    Value::Null
                };
                if crate::util::truthy(&t) {
                    Lookup::live(t)
                } else {
                    Lookup {
                        state: "unknown",
                        agent: Value::Null,
                        error: Some("tab get: no tab record in the reply".into()),
                    }
                }
            }
        }
    }

    pub fn read(&self, target: &str, source: &str, lines: i64) -> Result<String> {
        let r = self.run_nocheck(
            ["agent", "read", target, "--source", source, "--lines", &lines.to_string()].map(String::from).to_vec(),
        )?;
        Ok(match r {
            Some(Value::Object(_)) => {
                let r = r.unwrap();
                let res = result_of(&r);
                for k in ["text", "content"] {
                    if let Some(t) = g(res, k).as_str().filter(|t| !t.is_empty()) {
                        return Ok(t.to_string());
                    }
                }
                String::new()
            }
            Some(Value::String(t)) => t,
            Some(v) if crate::util::truthy(&v) => crate::util::pystr(&v),
            _ => String::new(),
        })
    }

    pub fn focus(&self, target: &str) -> Result<Option<Value>> {
        self.run(&["agent", "focus", target])
    }

    pub fn tab_create(&self, workspace: &str, cwd: &str, label: &str) -> Result<(String, String)> {
        let r = self
            .run(&["tab", "create", "--workspace", workspace, "--cwd", cwd, "--label", label, "--no-focus"])?
            .unwrap_or(Value::Null);
        let res = result_of(&r);
        let tab = g(g(res, "tab"), "tab_id").as_str();
        let pane = g(g(res, "root_pane"), "pane_id").as_str();
        match (tab, pane) {
            (Some(t), Some(p)) => Ok((t.to_string(), p.to_string())),
            _ => Err(Error::Herdr { msg: format!("tab create: unexpected reply {}", dumps(&r)), code: None }),
        }
    }

    pub fn tab_close(&self, tab: &str) -> Result<Option<Value>> {
        self.run(&["tab", "close", tab])
    }

    pub fn tab_rename(&self, tab: &str, label: &str) -> Result<Option<Value>> {
        self.run(&["tab", "rename", tab, label])
    }

    /// agent_not_ready (blocked at startup) is an error with the name still usable: returned as {"error": text}.
    pub fn agent_start(&self, name: &str, kind: &str, pane: &str, native: &[String], timeout_ms: i64) -> Value {
        let mut args: Vec<String> =
            ["agent", "start", name, "--kind", kind, "--pane", pane, "--timeout"].map(String::from).to_vec();
        args.push(timeout_ms.to_string());
        if !native.is_empty() {
            args.push("--".into());
            args.extend(native.iter().cloned());
        }
        match self.run_t(&args, timeout_ms as f64 / 1000.0 + 10.0, true) {
            Ok(v) => v.unwrap_or(Value::Null),
            Err(e) => json!({"error": e.to_string()}),
        }
    }

    pub fn agent_prompt(&self, target: &str, text: &str) -> Result<Option<Value>> {
        self.run(&["agent", "prompt", target, text])
    }

    pub fn report_metadata(
        &self,
        pane: &str,
        tokens: &[(String, String)],
        clear: &[String],
        labels: &[(String, String)],
    ) -> Result<Option<Value>> {
        let mut a: Vec<String> = ["pane", "report-metadata", pane, "--source", SOURCE].map(String::from).to_vec();
        for (k, v) in tokens {
            a.push("--token".into());
            a.push(format!("{k}={v}"));
        }
        for k in clear {
            a.push("--clear-token".into());
            a.push(k.clone());
        }
        for (k, v) in labels {
            a.push("--state-label".into());
            a.push(format!("{k}={v}"));
        }
        self.run_nocheck(a)
    }

    pub fn notify(&self, title: &str, body: Option<&str>, sound: &str) -> Result<Option<Value>> {
        let mut a: Vec<String> = vec!["notification".into(), "show".into(), cut(title, 80)];
        if let Some(b) = body.filter(|b| !b.is_empty()) {
            a.push("--body".into());
            a.push(cut(b, 300));
        }
        a.push("--sound".into());
        a.push(sound.into());
        self.run_nocheck(a)
    }

    pub fn plugin_list(&self, plugin: &str) -> Result<Option<Value>> {
        self.run_nocheck(["plugin", "list", "--plugin", plugin, "--json"].map(String::from).to_vec())
    }

    // ---- socket ----------------------------------------------------------------------------------------------

    fn connect(&self, timeout: f64) -> Result<UnixStream> {
        let p = self.socket_path.as_deref().ok_or(Error::Herdr { msg: "no HERDR_SOCKET_PATH".into(), code: None })?;
        let timeout = crate::util::finite_secs(timeout, 0.001);
        let deadline = Instant::now() + Duration::from_secs_f64(timeout);
        // a non-blocking connect, retried until the deadline while the listen backlog is full (EAGAIN): no helper
        // thread, nothing left behind on a timeout (re-review 18/11 N09)
        let s = loop {
            match connect_nonblocking(p, deadline) {
                Ok(s) => break s,
                Err(e) if e.raw_os_error() == Some(libc::EAGAIN) && Instant::now() < deadline => {
                    std::thread::sleep(Duration::from_millis(10))
                }
                Err(e) => return Err(Error::Herdr { msg: format!("{p}: {e}"), code: None }),
            }
        };
        let _ = s.set_read_timeout(Some(Duration::from_secs_f64(timeout)));
        let _ = s.set_write_timeout(Some(Duration::from_secs_f64(timeout)));
        Ok(s)
    }

    /// One newline-delimited JSON request; returns `result` or fails on `error`.
    pub fn call(&self, method: &str, params: Value) -> Result<Value> {
        self.call_timeout(method, params, 10.0)
    }

    /// call() with its own connect/read/write timeout in seconds (the agent hook: 2 s).
    pub fn call_timeout(&self, method: &str, params: Value, timeout: f64) -> Result<Value> {
        let timeout = crate::util::finite_secs(timeout, 0.001);
        let deadline = Instant::now() + Duration::from_secs_f64(timeout); // one budget: connect, write, read (H02)
        let left = || {
            deadline
                .checked_duration_since(Instant::now())
                .filter(|d| !d.is_zero())
                .ok_or_else(|| std::io::Error::new(std::io::ErrorKind::TimedOut, "socket deadline exceeded"))
        };
        let mut s = self.connect(timeout)?;
        let req = json!({"id": format!("handoffs:{method}"), "method": method, "params": params});
        let herr = |e: std::io::Error| Error::Herdr { msg: format!("{method}: {e}"), code: None };
        let request = format!("{}\n", dumps(&req));
        let mut bytes = request.as_bytes();
        while !bytes.is_empty() {
            s.set_write_timeout(Some(left().map_err(herr)?)).map_err(herr)?;
            let count = match s.write(bytes) {
                Ok(n) => n,
                Err(e) if e.kind() == std::io::ErrorKind::Interrupted => continue,
                Err(e) => return Err(herr(e)),
            };
            if count == 0 {
                return Err(herr(std::io::ErrorKind::WriteZero.into()));
            }
            bytes = &bytes[count..];
        }
        let mut line = Vec::new();
        let mut chunk = [0; 8192];
        loop {
            s.set_read_timeout(Some(left().map_err(herr)?)).map_err(herr)?;
            let count = match s.read(&mut chunk) {
                Ok(n) => n,
                Err(e) if e.kind() == std::io::ErrorKind::Interrupted => continue,
                Err(e) => return Err(herr(e)),
            };
            if count == 0 {
                return Err(herr(std::io::ErrorKind::UnexpectedEof.into()));
            }
            if let Some(end) = chunk[..count].iter().position(|&b| b == b'\n') {
                line.extend_from_slice(&chunk[..end]);
                break;
            }
            line.extend_from_slice(&chunk[..count]);
        }
        let fail = |what: &str| Err(Error::Herdr { msg: format!("{method}: {what}"), code: None });
        let Some(msg) = std::str::from_utf8(&line).ok().and_then(loads).filter(|m| m.is_object()) else {
            return fail("unparsable reply");
        };
        if let Some(e) = msg.get("error") {
            return Err(Error::Herdr { msg: format!("{method}: {}", crate::util::pyrepr(e)), code: None });
        }
        match msg.get("result") {
            Some(r) => Ok(r.clone()),
            None => fail("reply without a result"),
        }
    }

    /// agent list over the socket (the spinner's per-frame read: no process per frame).
    pub fn agents_socket(&self) -> Result<Vec<Value>> {
        self.agents_socket_t(3.0)
    }

    /// agents_socket with its own timeout (the status line: 1 s).
    pub fn agents_socket_t(&self, timeout: f64) -> Result<Vec<Value>> {
        let r = self.call_timeout("agent.list", json!({}), timeout)?;
        Ok(g(&r, "agents").as_array().cloned().unwrap_or_default())
    }

    /// pane report-metadata over the socket; merges with the pane's other tokens of this source.
    pub fn report_socket(&self, pane: &str, tokens: Value) -> Result<Value> {
        self.call_timeout("pane.report_metadata", json!({"pane_id": pane, "source": SOURCE, "tokens": tokens}), 3.0)
    }

    /// report_socket with a Herdr TTL (per token; none for a clear) and its own timeout (the agent hook).
    pub fn report_socket_ttl(&self, pane: &str, tokens: Value, ttl_ms: Option<i64>, timeout: f64) -> Result<Value> {
        let mut p = json!({"pane_id": pane, "source": SOURCE, "tokens": tokens});
        if let Some(t) = ttl_ms {
            p["ttl_ms"] = json!(t);
        }
        self.call_timeout("pane.report_metadata", p, timeout)
    }

    /// events.subscribe: the ack is read here; lines are then read through the returned Subscription.
    pub fn subscribe(&self, subs: Value, timeout: f64) -> Result<Subscription> {
        let mut s = self.connect(10.0)?;
        let req = json!({"id": "handoffs:sub", "method": "events.subscribe", "params": {"subscriptions": subs}});
        let herr = |e: std::io::Error| Error::Herdr { msg: format!("events.subscribe: {e}"), code: None };
        s.write_all(format!("{}\n", dumps(&req)).as_bytes()).map_err(herr)?;
        let mut sub = Subscription { stream: s, buf: Vec::new() };
        // Same rule as Python: the ack must be a JSON object with a result and no error (EOF is invalid too).
        let ack = sub.next_line()?.and_then(|l| loads(&l));
        let valid = matches!(&ack, Some(Value::Object(m)) if !m.contains_key("error") && m.contains_key("result"));
        if !valid {
            return Err(Error::Herdr { msg: "events.subscribe: invalid acknowledgement".into(), code: None });
        }
        sub.set_timeout(timeout);
        Ok(sub)
    }

    /// Agent panel: delegates this plugin tracks, plus anything blocked, attention first.
    pub fn view_set(&self) -> Result<Value> {
        self.call(
            "agent.view.set",
            json!({
                "source": SOURCE, "label": "hand-offs",
                "filter": {"op": "any", "filters": [
                    {"op": "exists", "field": {"token": "ho_attempt"}},
                    {"op": "in", "field": "status", "values": ["blocked"]}
                ]},
                "sort": [{"field": "attention", "order": "desc"}, {"field": "state_change_seq", "order": "desc"}]
            }),
        )
    }

    pub fn view_clear(&self) -> Result<Value> {
        self.call("agent.view.clear", json!({"source": SOURCE}))
    }
}

impl Default for Herdr {
    fn default() -> Self {
        Herdr::new()
    }
}

pub enum Next {
    Event(Value),
    Timeout,
    Closed,
}

pub struct Subscription {
    stream: UnixStream,
    buf: Vec<u8>,
}

impl Subscription {
    pub fn set_timeout(&self, timeout: f64) {
        let _ = self.stream.set_read_timeout(Some(Duration::from_secs_f64(crate::util::finite_secs(timeout, 0.001))));
    }
    /// One whole line, None at EOF (an unfinished last line is dropped, as in Python); invalid UTF-8 comes back
    /// as an empty line, which no JSON parse accepts. A read timeout is an Err of kind WouldBlock/TimedOut
    /// (partial data kept).
    fn next_line(&mut self) -> Result<Option<String>> {
        loop {
            if let Some(i) = self.buf.iter().position(|&b| b == b'\n') {
                let line: Vec<u8> = self.buf.drain(..=i).collect();
                return Ok(Some(String::from_utf8(line).unwrap_or_default()));
            }
            let mut chunk = [0u8; 8192];
            match self.stream.read(&mut chunk) {
                Ok(0) => {
                    self.buf.clear();
                    return Ok(None);
                }
                Ok(n) => self.buf.extend_from_slice(&chunk[..n]),
                Err(e) if e.kind() == std::io::ErrorKind::Interrupted => continue,
                Err(e) => {
                    return Err(Error::Herdr {
                        msg: format!("subscribe: {e}"),
                        code: Some(format!("io:{:?}", e.kind())),
                    })
                }
            }
        }
    }

    /// The next event envelope; Timeout when no whole line arrived in time; Closed at EOF.
    pub fn next(&mut self) -> std::result::Result<Next, Error> {
        loop {
            match self.next_line() {
                Ok(None) => return Ok(Next::Closed),
                Ok(Some(l)) => {
                    // Only JSON objects are events (Python skips anything else too).
                    if let Some(v) = loads(&l).filter(Value::is_object) {
                        return Ok(Next::Event(v));
                    }
                }
                Err(Error::Herdr { code: Some(c), .. }) if c == "io:WouldBlock" || c == "io:TimedOut" => {
                    return Ok(Next::Timeout)
                }
                Err(e) => return Err(e),
            }
        }
    }
}

/// connect(2) on a non-blocking AF_UNIX socket; an EINPROGRESS connect is waited for with poll until `deadline`.
/// The stream is returned in blocking mode (the callers set read/write timeouts).
fn connect_nonblocking(path: &str, deadline: Instant) -> std::io::Result<UnixStream> {
    use std::os::unix::io::FromRawFd;
    let bytes = path.as_bytes();
    unsafe {
        let mut addr: libc::sockaddr_un = std::mem::zeroed();
        if bytes.len() >= addr.sun_path.len() {
            return Err(std::io::Error::new(std::io::ErrorKind::InvalidInput, "socket path too long"));
        }
        addr.sun_family = libc::AF_UNIX as libc::sa_family_t;
        for (i, b) in bytes.iter().enumerate() {
            addr.sun_path[i] = *b as libc::c_char;
        }
        let fd = libc::socket(libc::AF_UNIX, libc::SOCK_STREAM | libc::SOCK_CLOEXEC | libc::SOCK_NONBLOCK, 0);
        if fd < 0 {
            return Err(std::io::Error::last_os_error());
        }
        let len = (std::mem::size_of::<libc::sa_family_t>() + bytes.len() + 1) as libc::socklen_t;
        if libc::connect(fd, &addr as *const libc::sockaddr_un as *const libc::sockaddr, len) != 0 {
            let e = std::io::Error::last_os_error();
            if e.raw_os_error() != Some(libc::EINPROGRESS) && e.raw_os_error() != Some(libc::EINTR) {
                libc::close(fd);
                return Err(e);
            }
            let ms = deadline.saturating_duration_since(Instant::now()).as_millis().min(i32::MAX as u128) as i32;
            let mut pfd = libc::pollfd { fd, events: libc::POLLOUT, revents: 0 };
            let mut err: libc::c_int = 0;
            let mut elen = std::mem::size_of::<libc::c_int>() as libc::socklen_t;
            let polled = crate::util::poll_retry(&mut pfd, ms).unwrap_or(-1);
            if polled != 1
                || libc::getsockopt(
                    fd,
                    libc::SOL_SOCKET,
                    libc::SO_ERROR,
                    &mut err as *mut _ as *mut libc::c_void,
                    &mut elen,
                ) != 0
                || err != 0
            {
                libc::close(fd);
                return Err(if err != 0 {
                    std::io::Error::from_raw_os_error(err)
                } else {
                    std::io::Error::new(std::io::ErrorKind::TimedOut, "connect timed out")
                });
            }
        }
        let stream = UnixStream::from_raw_fd(fd);
        stream.set_nonblocking(false)?;
        Ok(stream)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::os::unix::net::UnixListener;

    /// A one-shot Herdr socket: the first connection gets `reply` and is closed.
    fn serve(reply: &'static [u8]) -> (Herdr, std::path::PathBuf) {
        let dir = std::env::temp_dir().join(format!("handoffs-sub-{}-{}", std::process::id(), reply.len()));
        let _ = std::fs::create_dir_all(&dir);
        let path = dir.join(format!("h{:p}.sock", reply.as_ptr()));
        let _ = std::fs::remove_file(&path);
        let listener = UnixListener::bind(&path).unwrap();
        std::thread::spawn(move || {
            if let Ok((mut conn, _)) = listener.accept() {
                let mut req = [0u8; 4096];
                let _ = conn.read(&mut req);
                let _ = conn.write_all(reply);
            }
        });
        (Herdr { bin: "herdr".into(), socket_path: Some(path.to_string_lossy().into_owned()) }, path)
    }

    fn subscribed(reply: &'static [u8]) -> Result<Subscription> {
        let (h, path) = serve(reply);
        let r = h.subscribe(json!([]), 1.0);
        if let Some(dir) = path.parent() {
            let _ = std::fs::remove_dir_all(dir);
        }
        r
    }

    #[test]
    fn ack_must_be_a_whole_object_line_with_a_result() {
        // Same rule as handoffs/herdr.py subscribe(): these all fail there too.
        for bad in [
            &b"{\"result\":{}}"[..],
            b"{\"result\":\"\xff\"}\n",
            b"{\"error\":\"x\",\"result\":{}}\n",
            b"[]\n",
            b"{}\n",
            b"not json\n",
            b"",
        ] {
            let bad: &'static [u8] = Box::leak(bad.to_vec().into_boxed_slice());
            assert!(subscribed(bad).is_err(), "accepted {:?}", String::from_utf8_lossy(bad));
        }
        assert!(subscribed(b"{\"result\":{}}\n").is_ok());
    }

    #[test]
    fn non_object_lines_are_not_events() {
        let mut sub =
            subscribed(b"{\"result\":{}}\nnull\n[]\n{\"event\":\"pane.closed\",\"data\":{}}\n{\"x\":").unwrap();
        assert!(matches!(sub.next(), Ok(Next::Event(v)) if v["event"] == "pane.closed"));
        // The unfinished last line is dropped at EOF, as in Python.
        assert!(matches!(sub.next(), Ok(Next::Closed)));
    }
}
