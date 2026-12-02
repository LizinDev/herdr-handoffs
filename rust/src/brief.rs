//! What a hand-off needs from a brief file: the attempt ID, the ACK line and the report path (handoffs/brief.py).
use crate::util::{expanduser, ostr};
use regex::Regex;
use serde_json::{json, Value};
use std::sync::OnceLock;

struct Res {
    attempt: Regex,
    loose: Regex,
    report: Regex,
    bare: Regex,
    output: Regex,
}

fn res() -> &'static Res {
    static R: OnceLock<Res> = OnceLock::new();
    R.get_or_init(|| Res {
        attempt: Regex::new(r"(?im)^\s*Attempt(?: ID)?\s*:\s*`?([A-Za-z0-9][A-Za-z0-9_.:-]*\.a\d+)`?").unwrap(),
        loose: Regex::new(r"\b([A-Z][A-Z0-9-]{2,}-\d{8}(?:-[0-9A-Za-z]+)?\.a\d+)\b").unwrap(),
        report: Regex::new(r#"`?((?:~|/)[^\s`'"]*?/[^\s`'"/]*REPORT[^\s`'"/]*\.md)`?"#).unwrap(),
        bare: Regex::new(r#"`([^\s`/]*REPORT[^\s`/]*\.md)`"#).unwrap(),
        output: Regex::new(r"(?im)^\s*(?:#+\s*)?Output\s*:?\s*$").unwrap(),
    })
}

/// Python's \d and \s are Unicode-aware on str patterns; so are Rust's. `$` in multiline mode also matches before
/// "\n" in both.
pub fn parse(text: &str) -> Value {
    let r = res();
    let attempt =
        r.attempt.captures(text).or_else(|| r.loose.captures(text)).map(|c| c.get(1).unwrap().as_str().to_string());
    let mut chunks: Vec<&str> = vec![];
    if let Some(m) = r.output.find(text) {
        chunks.push(&text[m.end()..]);
    }
    chunks.push(text);
    let mut report = None;
    for ch in chunks {
        if let Some(c) = r.report.captures(ch).or_else(|| r.bare.captures(ch)) {
            report = Some(c.get(1).unwrap().as_str().to_string());
            break;
        }
    }
    json!({
        "attempt": ostr(attempt.as_deref()),
        "ack": attempt.as_ref().map(|a| json!(format!("ACK {a}"))).unwrap_or(Value::Null),
        "report": ostr(report.as_deref()),
    })
}

pub fn load(path: &str) -> std::io::Result<Value> {
    let p = expanduser(path);
    let raw = std::fs::read(&p)?;
    let mut info = parse(&String::from_utf8_lossy(&raw));
    let resolved = std::fs::canonicalize(&p).unwrap_or_else(|_| crate::util::abspath(&p));
    info["brief"] = json!(resolved.display().to_string());
    if let Some(rep) = info["report"].as_str().map(String::from) {
        if !rep.starts_with('/') && !rep.starts_with('~') {
            let parent = resolved.parent().map(|x| x.to_path_buf()).unwrap_or_default();
            info["report"] = json!(parent.join(rep).display().to_string());
        }
    }
    Ok(info)
}

/// The one-line prompt of the review-round template.
pub fn one_line_prompt(info: &Value) -> String {
    let s = |k: &str| crate::util::pystr(&info[k]);
    format!(
        "Attempt ID: {}. Read the brief {} and do what it says, within its limits. The first line of your final reply must be exactly: {}",
        s("attempt"),
        s("brief"),
        s("ack")
    )
}
