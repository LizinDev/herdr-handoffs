//! The event-complete per-attempt observer (IR-02, PLAN D7), as handoffs/observer.py.
//!
//! One `step` = read Herdr (or reuse the last read), record the agent status when it changed (this timestamps the
//! idle/done transition), gather the transcript/report facts, then — under the ledger lock, as a compare-and-set on
//! the newest entry — evaluate and append at most one phase transition. Only the process that appended a transition
//! updates the sidebar and notifies. `run` repeats `step` on a file-stat tick until a bounded terminal result.
use crate::assess::{self, Eval, Facts, FINAL};
use crate::error::Result;
use crate::herdr::{Herdr, Lookup};
use crate::ledger::Ledger;
use crate::util::{g, parse_v, sha256_hex, truthy, Ts};
use crate::{display, paths, transcripts};
use serde_json::{json, Value};
use std::os::unix::fs::OpenOptionsExt;
use std::os::unix::io::AsRawFd;

pub const STOP: [&str; 4] = ["completed", "limited", "gone", "closed"];
pub const FOLLOWUP: [&str; 2] = ["no_ack", "no_report"];

/// A held non-blocking flock; None when another process holds it.
pub struct Single(#[allow(dead_code)] std::fs::File);

pub fn try_single(dir: &str, key_hex: String) -> Option<Single> {
    let d = paths::private_subdir(dir);
    let f = std::fs::OpenOptions::new()
        .read(true)
        .write(true)
        .create(true)
        .truncate(false)
        .mode(0o600)
        .open(d.join(format!("{key_hex}.lock")))
        .ok()?;
    if !crate::util::flock_retry(f.as_raw_fd(), libc::LOCK_EX | libc::LOCK_NB) {
        return None;
    }
    Some(Single(f))
}

/// Start `handoffs observe <attempt>` detached (own session, no stdio). The only process the hook starts.
pub fn spawn(attempt: &str) {
    let _ = crate::spawn_detached(&["observe", attempt]);
}

pub struct StepResult {
    pub eval: Eval,
    pub entry: Option<Value>,
    pub changed: bool,
    pub observer: Option<bool>,
}

impl StepResult {
    pub fn pending(&self) -> &str {
        self.eval.pending.as_deref().unwrap_or("")
    }
    pub fn status(&self) -> Option<&str> {
        self.eval.status.as_str()
    }
}

/// (transcript path, its mtime in ns, report state, agent status) at the last full evaluation.
type Sig = (String, Option<i64>, (String, Option<String>), Value);

pub struct Observer<'a> {
    pub attempt: String,
    pub herdr: &'a Herdr,
    pub ledger: &'a Ledger,
    pub cfg: Value,
    pub live: Option<Lookup>,
    pub read_at: Option<Ts>,
    sig: Option<Sig>,
    facts: Option<Facts>,
}

impl<'a> Observer<'a> {
    pub fn new(attempt: &str, herdr: &'a Herdr, ledger: &'a Ledger, cfg: Value) -> Observer<'a> {
        Observer { attempt: attempt.into(), herdr, ledger, cfg, live: None, read_at: None, sig: None, facts: None }
    }

    /// Reuse the last live record, with the newest status a hook recorded in the ledger.
    fn status_from_ledger(&self, entry: &Value) -> Option<Lookup> {
        let l = self.live.clone()?;
        if !l.is_live() {
            return Some(l);
        }
        let mut a = l.agent.clone();
        if truthy(g(entry, "status")) {
            a["agent_status"] = g(entry, "status").clone();
        }
        Some(Lookup::live(a))
    }

    /// Append a `status` event when Herdr's status for the pane differs from the ledger's last one.
    fn record_status(&self, entry: Value, live: &Lookup, source: Option<&Value>) -> Result<Value> {
        if !live.is_live() || !assess::same_agent(&entry, &live.agent) {
            return Ok(entry);
        }
        let st = g(&live.agent, "agent_status");
        let sess = assess::session_of(&live.agent);
        let new_sess = |e: &Value| sess.as_ref().filter(|s| *s != g(e, "session")).cloned();
        let due = |e: &Value| (truthy(st) && st != g(e, "status")) || new_sess(e).is_some();
        if !due(&entry) {
            return Ok(entry);
        }
        self.ledger.locked(|| {
            let e = match self.ledger.entry(&self.attempt)? {
                None => return Ok(entry.clone()),
                Some(e) if e["last_seq"] != entry["last_seq"] || !due(&e) => return Ok(entry.clone()),
                Some(e) => e,
            };
            let src = source.cloned().unwrap_or_else(|| {
                json!({"kind": "herdr", "pane_id": g(&entry, "pane"),
                       "state_seq": g(&live.agent, "state_change_seq")})
            });
            let status = if truthy(st) { st.clone() } else { g(&e, "status").clone() };
            let mut fields = vec![("status", status), ("source", src)];
            if let Some(s) = new_sess(&e) {
                fields.push(("agent_session", s));
            }
            self.ledger.append("status", &self.attempt, None, fields)?;
            Ok(self.ledger.entry(&self.attempt)?.unwrap_or(entry.clone()))
        })
    }

    pub fn step(&mut self, read_herdr: bool, now: Option<Ts>, source: Option<&Value>) -> Result<StepResult> {
        let Some(mut entry) = self.ledger.entry(&self.attempt)? else {
            return Ok(StepResult {
                eval: Eval { pending: Some("unknown attempt".into()), ..Default::default() },
                entry: None,
                changed: false,
                observer: None,
            });
        };
        if truthy(g(&entry, "closed")) || assess::is(g(&entry, "phase"), &FINAL) {
            return Ok(StepResult {
                eval: Eval { pending: Some("final".into()), ..Default::default() },
                entry: Some(entry),
                changed: false,
                observer: None,
            });
        }
        if read_herdr || self.live.is_none() {
            let l = self.herdr.lookup(g(&entry, "pane").as_str().unwrap_or(""));
            self.read_at = Some(Ts::now());
            entry = self.record_status(entry, &l, source)?;
            self.live = Some(l);
        }
        let live = if read_herdr { self.live.clone() } else { self.status_from_ledger(&entry) };
        let facts = self.facts_for(&entry, live.as_ref())?;
        let now = now.unwrap_or_else(Ts::now);
        let (res, cur, changed) = self.ledger.locked(|| -> Result<(Eval, Value, bool)> {
            let cur = self.ledger.entry(&self.attempt)?.unwrap_or(Value::Null);
            if cur.is_null() || cur["last_seq"] != entry["last_seq"] {
                return Ok((Eval { pending: Some("ledger changed".into()), ..Default::default() }, cur, false));
            }
            let res = assess::evaluate(&cur, live.as_ref(), &facts, now, &self.cfg);
            if let Some(phase) = &res.phase {
                let mut f =
                    vec![("phase", json!(phase)), ("detail", json!(res.detail)), ("source", res.source.clone())];
                if let Some(a) = &res.ack_state {
                    f.push(("ack_state", json!(a)));
                }
                self.ledger.append("phase", &self.attempt, None, f)?;
                if phase == "completed" {
                    if let Some(tr) = res.transcript.as_ref().filter(|t| truthy(t)) {
                        let mut f = vec![("source", json!({"kind": "transcript", "file": g(tr, "file")}))];
                        for k in ["model", "output_tokens", "input_tokens", "peak_context", "wall_s"] {
                            f.push((k, g(tr, k).clone()));
                        }
                        self.ledger.append("usage", &self.attempt, None, f)?;
                    }
                }
                let cur = self.ledger.entry(&self.attempt)?.unwrap_or(cur);
                return Ok((res, cur, true));
            }
            Ok((res, cur, false))
        })?;
        if changed {
            let tr = res.transcript.clone().unwrap_or(Value::Null);
            display::show(self.herdr, &cur, &tr);
            display::notify(self.herdr, &self.cfg, &cur, &tr);
        }
        if res.pending.as_deref() == Some("ledger changed") {
            self.live = None;
        }
        Ok(StepResult { eval: res, entry: (!cur.is_null()).then_some(cur), changed, observer: None })
    }

    /// gather(), but the transcript is parsed again only when its mtime, the report state or the status changed.
    fn facts_for(&mut self, entry: &Value, live: Option<&Lookup>) -> Result<Facts> {
        let Some(l) = live.filter(|l| l.is_live()) else { return assess::gather(entry, live, self.herdr) };
        let f = transcripts::locate(&assess::transcript_agent(entry, &l.agent), assess::since_of(entry).as_deref());
        let mt = f.as_ref().and_then(|p| crate::util::mtime(p)).map(|x| (x * 1e9) as i64);
        let rep = assess::report_state(g(entry, "report"), parse_v(g(entry, "prompted_at")));
        let sig = (
            f.map(|p| p.display().to_string()).unwrap_or_else(|| "None".into()),
            mt,
            rep,
            g(&l.agent, "agent_status").clone(),
        );
        if self.facts.is_none() || self.sig.as_ref() != Some(&sig) {
            self.facts = Some(assess::gather(entry, live, self.herdr)?);
            self.sig = Some(sig);
        }
        Ok(self.facts.clone().unwrap())
    }

    /// Step until a bounded terminal result. `wake(timeout)` blocks for at most `timeout` seconds and returns true
    /// when a Herdr event for the pane arrived (None: tick only). `on_step` returning false stops the loop.
    pub fn run(
        &mut self,
        mut wake: Option<&mut dyn FnMut(f64) -> bool>,
        detached: bool,
        max_s: Option<f64>,
        mut on_step: Option<&mut dyn FnMut(&StepResult) -> bool>,
    ) -> Result<Option<String>> {
        let cfg = self.cfg.clone();
        let tick = paths::cfg_f(&cfg, "tick_s", 2.0);
        let recheck = paths::cfg_f(&cfg, "herdr_recheck_s", 30.0);
        let max_s = max_s.unwrap_or_else(|| {
            let m = paths::cfg_f(&cfg, "observer_max_s", 0.0);
            if m != 0.0 {
                m
            } else {
                paths::cfg_f(&cfg, "settle_s", 20.0)
                    + paths::cfg_f(&cfg, "report_grace_s", 120.0)
                    + paths::cfg_f(&cfg, "followup_s", 1800.0)
                    + 60.0
            }
        });
        let start = Ts::now();
        let mut event = true;
        loop {
            let due = event || self.read_at.map(|r| Ts::now().minus(&r) >= recheck).unwrap_or(true);
            let res = self.step(due, None, None)?;
            if let Some(cb) = on_step.as_mut() {
                if !cb(&res) {
                    return Ok(res.entry.as_ref().and_then(|e| g(e, "phase").as_str().map(String::from)));
                }
            }
            let Some(e) = res.entry.as_ref() else { return Ok(None) };
            let phase = g(e, "phase").as_str().unwrap_or("").to_string();
            if truthy(g(e, "closed")) || STOP.contains(&phase.as_str()) {
                return Ok(Some(phase));
            }
            let now = Ts::now();
            if FOLLOWUP.contains(&phase.as_str()) {
                let since = parse_v(g(e, "phase_ts")).unwrap_or(now);
                if now.minus(&since) >= paths::cfg_f(&cfg, "followup_s", 1800.0) {
                    return Ok(Some(phase));
                }
            } else if detached
                && matches!(res.status(), Some("working") | Some("blocked"))
                && self.live.as_ref().map(|l| l.is_live()).unwrap_or(false)
            {
                return Ok(Some(phase)); // left idle: the next idle/done hook starts a new observer
            }
            if now.minus(&start) >= max_s {
                return Ok(Some(phase));
            }
            match wake.as_mut() {
                None => {
                    std::thread::sleep(std::time::Duration::from_secs_f64(crate::util::finite_secs(tick, 0.0)));
                    event = false;
                }
                Some(w) => event = w(tick),
            }
        }
    }
}

/// `handoffs observe <attempt>`: the detached observer. Exits at once if another one runs for this attempt.
pub fn observe(attempt: &str, herdr: &Herdr, ledger: &Ledger, cfg: Value) -> Result<Option<String>> {
    let key = sha256_hex(attempt.as_bytes())[..32].to_string();
    let Some(_lock) = try_single("observers", key) else { return Ok(None) };
    Observer::new(attempt, herdr, ledger, cfg).run(None, true, None, None)
}
