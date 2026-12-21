//! Shared helpers: Python-shaped JSON access and output, ISO 8601 times with a zone (the Python
//! `datetime.isoformat`/`fromisoformat` behaviour the ledger relies on), SHA-256, shlex quoting, char slicing.
use serde_json::ser::Formatter;
use serde_json::{Map, Value};
use std::io;

pub type Obj = Map<String, Value>;

pub static NULL: Value = Value::Null;

// ---- Python-like access ----------------------------------------------------------------------------------------

/// `d.get(k)` on any value: Null when `v` is not an object or the key is absent.
pub fn g<'a>(v: &'a Value, k: &str) -> &'a Value {
    match v {
        Value::Object(m) => m.get(k).unwrap_or(&NULL),
        _ => &NULL,
    }
}

/// Python truthiness.
pub fn truthy(v: &Value) -> bool {
    match v {
        Value::Null => false,
        Value::Bool(b) => *b,
        Value::Number(n) => n.as_f64().map(|f| f != 0.0).unwrap_or(true),
        Value::String(s) => !s.is_empty(),
        Value::Array(a) => !a.is_empty(),
        Value::Object(o) => !o.is_empty(),
    }
}

/// `v or ""` for display, and `str(v)` for non-strings (Python's f-string of the value).
pub fn pystr(v: &Value) -> String {
    match v {
        Value::Null => "None".into(),
        Value::Bool(true) => "True".into(),
        Value::Bool(false) => "False".into(),
        Value::String(s) => s.clone(),
        Value::Number(n) => {
            if let Some(f) = n.as_f64().filter(|_| n.is_f64()) {
                pyfloat(f)
            } else {
                n.to_string()
            }
        }
        other => dumps(other),
    }
}

/// Python's `repr()` of a str: single quotes unless the text has a single quote and no double quote.
/// The OS's reason for an I/O error without Rust's " (os error N)" suffix: Python's `OSError.strerror`.
pub fn os_reason(e: &std::io::Error) -> String {
    let s = e.to_string();
    match s.rfind(" (os error ") {
        Some(i) if s.ends_with(')') => s[..i].to_string(),
        _ => s,
    }
}

pub fn pyrepr_str(t: &str) -> String {
    let q = if t.contains('\'') && !t.contains('"') { '"' } else { '\'' };
    let mut o = String::new();
    o.push(q);
    for c in t.chars() {
        match c {
            '\\' => o.push_str("\\\\"),
            '\n' => o.push_str("\\n"),
            '\r' => o.push_str("\\r"),
            '\t' => o.push_str("\\t"),
            c if c == q => {
                o.push('\\');
                o.push(c)
            }
            c if (c as u32) < 0x20 || c as u32 == 0x7f => o.push_str(&format!("\\x{:02x}", c as u32)),
            c => o.push(c),
        }
    }
    o.push(q);
    o
}

/// `repr()` of a JSON value as Python would print the decoded object (None, True, 'text', {...}).
pub fn pyrepr(v: &Value) -> String {
    match v {
        Value::String(t) => pyrepr_str(t),
        Value::Array(a) => format!("[{}]", a.iter().map(pyrepr).collect::<Vec<_>>().join(", ")),
        Value::Object(m) => format!(
            "{{{}}}",
            m.iter().map(|(k, v)| format!("{}: {}", pyrepr_str(k), pyrepr(v))).collect::<Vec<_>>().join(", ")
        ),
        other => pystr(other),
    }
}

pub fn pyfloat(f: f64) -> String {
    if f.is_finite() && f == f.trunc() && f.abs() < 1e16 {
        format!("{f:.1}")
    } else {
        format!("{f}")
    }
}

/// A number as f64 (ints and floats; bools are not numbers here).
pub fn num(v: &Value) -> Option<f64> {
    match v {
        Value::Number(n) => n.as_f64(),
        _ => None,
    }
}

pub fn obj(pairs: Vec<(&str, Value)>) -> Value {
    let mut m = Obj::new();
    for (k, v) in pairs {
        m.insert(k.to_string(), v);
    }
    Value::Object(m)
}

pub fn ostr(o: Option<&str>) -> Value {
    o.map(|x| Value::String(x.to_string())).unwrap_or(Value::Null)
}

/// Python `text[:n]` (code points).
pub fn cut(t: &str, n: usize) -> String {
    t.chars().take(n).collect()
}

pub fn clen(t: &str) -> usize {
    t.chars().count()
}

/// f"{x:w}" for strings (left aligned, padded by code points).
pub fn ljust(t: &str, w: usize) -> String {
    let n = clen(t);
    if n >= w {
        t.to_string()
    } else {
        format!("{}{}", t, " ".repeat(w - n))
    }
}

pub fn rjust(t: &str, w: usize) -> String {
    let n = clen(t);
    if n >= w {
        t.to_string()
    } else {
        format!("{}{}", " ".repeat(w - n), t)
    }
}

/// f"{n:,}" for an integer.
pub fn thousands(n: i64) -> String {
    let neg = n < 0;
    let d = n.unsigned_abs().to_string();
    let mut o = String::new();
    for (i, c) in d.chars().enumerate() {
        if i > 0 && (d.len() - i).is_multiple_of(3) {
            o.push(',');
        }
        o.push(c);
    }
    if neg {
        format!("-{o}")
    } else {
        o
    }
}

// ---- JSON output the way Python's json.dumps writes it ------------------------------------------------------------

/// json.dumps separators (", ", ": "), optional indent (json.dumps(indent=n)), optional ensure_ascii.
pub struct PyFmt {
    indent: Option<usize>,
    ascii: bool,
    level: usize,
    has_value: bool,
}

impl PyFmt {
    fn nl(&self, w: &mut (impl io::Write + ?Sized)) -> io::Result<()> {
        if let Some(n) = self.indent {
            w.write_all(b"\n")?;
            for _ in 0..(n * self.level) {
                w.write_all(b" ")?;
            }
        }
        Ok(())
    }
}

impl Formatter for PyFmt {
    fn begin_array<W: ?Sized + io::Write>(&mut self, w: &mut W) -> io::Result<()> {
        self.level += 1;
        self.has_value = false;
        w.write_all(b"[")
    }
    fn end_array<W: ?Sized + io::Write>(&mut self, w: &mut W) -> io::Result<()> {
        self.level -= 1;
        if self.has_value {
            self.nl(w)?;
        }
        w.write_all(b"]")
    }
    fn begin_array_value<W: ?Sized + io::Write>(&mut self, w: &mut W, first: bool) -> io::Result<()> {
        if !first {
            w.write_all(if self.indent.is_some() { b"," } else { b", " })?;
        }
        self.nl(w)
    }
    fn end_array_value<W: ?Sized + io::Write>(&mut self, _w: &mut W) -> io::Result<()> {
        self.has_value = true;
        Ok(())
    }
    fn begin_object<W: ?Sized + io::Write>(&mut self, w: &mut W) -> io::Result<()> {
        self.level += 1;
        self.has_value = false;
        w.write_all(b"{")
    }
    fn end_object<W: ?Sized + io::Write>(&mut self, w: &mut W) -> io::Result<()> {
        self.level -= 1;
        if self.has_value {
            self.nl(w)?;
        }
        w.write_all(b"}")
    }
    fn begin_object_key<W: ?Sized + io::Write>(&mut self, w: &mut W, first: bool) -> io::Result<()> {
        if !first {
            w.write_all(if self.indent.is_some() { b"," } else { b", " })?;
        }
        self.nl(w)
    }
    fn begin_object_value<W: ?Sized + io::Write>(&mut self, w: &mut W) -> io::Result<()> {
        w.write_all(b": ")
    }
    fn end_object_value<W: ?Sized + io::Write>(&mut self, _w: &mut W) -> io::Result<()> {
        self.has_value = true;
        Ok(())
    }
    fn write_f64<W: ?Sized + io::Write>(&mut self, w: &mut W, v: f64) -> io::Result<()> {
        w.write_all(pyfloat_json(v).as_bytes())
    }
    fn write_string_fragment<W: ?Sized + io::Write>(&mut self, w: &mut W, frag: &str) -> io::Result<()> {
        if !self.ascii || frag.is_ascii() {
            return w.write_all(frag.as_bytes());
        }
        let mut buf = [0u16; 2];
        for c in frag.chars() {
            if c.is_ascii() {
                w.write_all(&[c as u8])?;
            } else {
                for u in c.encode_utf16(&mut buf) {
                    write!(w, "\\u{u:04x}")?;
                }
            }
        }
        Ok(())
    }
}

/// float repr as json.dumps writes it (repr(float)).
fn pyfloat_json(f: f64) -> String {
    if f.is_nan() {
        return "NaN".into();
    }
    if f.is_infinite() {
        return if f > 0.0 { "Infinity".into() } else { "-Infinity".into() };
    }
    let r = format!("{f:?}"); // shortest round-trip, e.g. 0.1, 1e16 -> "1e16"
    if r.contains('e') {
        // Python: 1e+16, 1e-07
        let (m, e) = r.split_once('e').unwrap();
        let ei: i32 = e.parse().unwrap_or(0);
        return format!("{}e{}{:02}", m, if ei < 0 { "-" } else { "+" }, ei.abs());
    }
    let a = f.abs();
    if a != 0.0 && (a >= 1e16 || a < 1e-4) {
        // Python switches to exponent notation at 1e16 and below 1e-4
        let e = format!("{f:e}");
        let (m, ex) = e.split_once('e').unwrap();
        let ei: i32 = ex.parse().unwrap_or(0);
        return format!("{}e{}{:02}", m, if ei < 0 { "-" } else { "+" }, ei.abs());
    }
    r
}

fn dump_with(v: &Value, indent: Option<usize>, ascii: bool) -> String {
    let mut out = Vec::new();
    let fmt = PyFmt { indent, ascii, level: 0, has_value: false };
    let mut ser = serde_json::Serializer::with_formatter(&mut out, fmt);
    serde::Serialize::serialize(v, &mut ser).expect("serialize");
    String::from_utf8(out).expect("utf8")
}

/// json.dumps(v) (ensure_ascii=True, Python separators).
pub fn dumps(v: &Value) -> String {
    dump_with(v, None, true)
}

/// json.dumps(v, ensure_ascii=False).
pub fn dumps_utf8(v: &Value) -> String {
    dump_with(v, None, false)
}

/// json.dumps(v, indent=n).
pub fn dumps_indent(v: &Value, n: usize) -> String {
    dump_with(v, Some(n), true)
}

/// json.loads that only accepts what Python's would (serde_json is stricter about NaN; fine for our inputs).
pub fn loads(t: &str) -> Option<Value> {
    serde_json::from_str(t.trim_matches(|c: char| c.is_ascii_whitespace())).ok()
}

/// `loads`, but for the status line's input it reads what Python's `json.loads` reads in one more case: a number
/// outside the f64 range (`1e400`, a 400-digit integer) and the `NaN`, `Infinity`, `-Infinity` literals become
/// `null`, so one such field no longer drops the whole document. Python keeps them as values that its range checks
/// then reject, so the fields that were valid read the same in both builds. Only tokens that are exact JSON numbers
/// are rewritten: a malformed one (`-`, `1.2.3`, `1e`) still fails the parse, as in Python. An integer of more than
/// 4300 digits fails it too, like Python's default int limit (`json.loads` raises). The rewrite runs only when the
/// strict parse fails. Other serde/Python differences (lone surrogates, nesting depth) are not covered.
pub fn loads_lenient(t: &str) -> Option<Value> {
    loads(t).or_else(|| loads(&null_unrepresentable(t)?))
}

/// Python's default limit on the digits of an int parsed from text (`sys.get_int_max_str_digits()`).
const PY_INT_MAX_DIGITS: usize = 4300;

/// `-?(0|[1-9][0-9]*)(\.[0-9]+)?([eE][+-]?[0-9]+)?`, the JSON number grammar, on the whole token.
fn json_number(tok: &[u8]) -> bool {
    let digits = |i: usize| tok[i.min(tok.len())..].iter().take_while(|c| c.is_ascii_digit()).count();
    let mut i = usize::from(tok.first() == Some(&b'-'));
    match tok.get(i) {
        Some(b'0') => i += 1,
        Some(b'1'..=b'9') => i += digits(i),
        _ => return false,
    }
    if tok.get(i) == Some(&b'.') {
        let n = digits(i + 1);
        if n == 0 {
            return false;
        }
        i += 1 + n;
    }
    if matches!(tok.get(i), Some(b'e' | b'E')) {
        i += 1;
        if matches!(tok.get(i), Some(b'+' | b'-')) {
            i += 1;
        }
        let n = digits(i);
        if n == 0 {
            return false;
        }
        i += n;
    }
    i == tok.len()
}

/// The text with every non-finite number and NaN/Infinity literal outside strings replaced by `null`. None when an
/// integer is longer than Python accepts.
fn null_unrepresentable(t: &str) -> Option<String> {
    let b = t.as_bytes();
    let mut out = String::with_capacity(t.len());
    let (mut i, mut start) = (0, 0);
    while i < b.len() {
        let c = b[i];
        if c == b'"' {
            // skip the string, escapes included
            i += 1;
            while i < b.len() && b[i] != b'"' {
                i += if b[i] == b'\\' { 2 } else { 1 };
            }
            i += 1;
            continue;
        }
        let word = |w: &str| b[i..].starts_with(w.as_bytes());
        let len = if word("-Infinity") {
            9
        } else if c == b'-' || c.is_ascii_digit() {
            let n = b[i..].iter().take_while(|&&x| x.is_ascii_digit() || b"+-.eE".contains(&x)).count();
            let tok = &t[i..i + n];
            let integer = !tok.contains(['.', 'e', 'E']);
            if json_number(tok.as_bytes()) && integer && tok.trim_start_matches('-').len() > PY_INT_MAX_DIGITS {
                return None;
            }
            if !json_number(tok.as_bytes()) || tok.parse::<f64>().is_ok_and(f64::is_finite) {
                i += n; // a finite number stays; a malformed token stays for serde to refuse
                continue;
            }
            n
        } else if word("NaN") {
            3
        } else if word("Infinity") {
            8
        } else {
            i += 1;
            continue;
        };
        out.push_str(&t[start..i]);
        out.push_str("null");
        i += len;
        start = i;
    }
    out.push_str(&t[start.min(t.len())..]);
    Some(out)
}

// ---- time ------------------------------------------------------------------------------------------------------

/// An aware time: UTC microseconds since the epoch and the offset it was written with.
#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub struct Ts {
    pub us: i64,
    pub off: i32,
}

impl PartialOrd for Ts {
    fn partial_cmp(&self, o: &Self) -> Option<std::cmp::Ordering> {
        Some(self.cmp(o))
    }
}
impl Ord for Ts {
    fn cmp(&self, o: &Self) -> std::cmp::Ordering {
        self.us.cmp(&o.us)
    }
}

pub fn local_offset(epoch_s: i64) -> i32 {
    unsafe {
        let t: libc::time_t = epoch_s as libc::time_t;
        let mut tm: libc::tm = std::mem::zeroed();
        if libc::localtime_r(&t, &mut tm).is_null() {
            return 0;
        }
        tm.tm_gmtoff as i32
    }
}

impl Ts {
    pub fn now() -> Ts {
        let d = std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).unwrap_or_default();
        Ts::local_us(d.as_micros() as i64)
    }
    /// `datetime.fromtimestamp(t).astimezone()`
    pub fn local_us(us: i64) -> Ts {
        Ts { us, off: local_offset(us.div_euclid(1_000_000)) }
    }
    pub fn local_secs(s: f64) -> Ts {
        Ts::local_us((s * 1e6).round() as i64)
    }
    pub fn secs(&self) -> f64 {
        self.us as f64 / 1e6
    }
    /// (self - other).total_seconds()
    pub fn minus(&self, o: &Ts) -> f64 {
        (i128::from(self.us) - i128::from(o.us)) as f64 / 1e6
    }
    pub fn add_secs(&self, s: f64) -> Ts {
        Ts { us: self.us.saturating_add((s * 1e6).round() as i64), off: self.off }
    }
    fn parts(&self) -> (i64, u32, u32, u32, u32, u32, u32) {
        let lus = self.us.saturating_add(self.off as i64 * 1_000_000);
        let secs = lus.div_euclid(1_000_000);
        let micro = lus.rem_euclid(1_000_000) as u32;
        let days = secs.div_euclid(86400);
        let sod = secs.rem_euclid(86400) as u32;
        let (y, m, d) = civil_from_days(days);
        (y, m, d, sod / 3600, sod % 3600 / 60, sod % 60, micro)
    }
    fn zone(&self) -> String {
        let o = self.off;
        let sign = if o < 0 { '-' } else { '+' };
        let a = o.abs();
        if a % 60 != 0 {
            format!("{}{:02}:{:02}:{:02}", sign, a / 3600, a % 3600 / 60, a % 60)
        } else {
            format!("{}{:02}:{:02}", sign, a / 3600, a % 3600 / 60)
        }
    }
    /// isoformat(timespec="milliseconds")
    pub fn iso_ms(&self) -> String {
        let (y, mo, d, h, mi, s, us) = self.parts();
        format!("{:04}-{:02}-{:02}T{:02}:{:02}:{:02}.{:03}{}", y, mo, d, h, mi, s, us / 1000, self.zone())
    }
    /// isoformat() (microseconds only when not zero)
    pub fn iso(&self) -> String {
        let (y, mo, d, h, mi, s, us) = self.parts();
        let frac = if us != 0 { format!(".{us:06}") } else { String::new() };
        format!("{:04}-{:02}-{:02}T{:02}:{:02}:{:02}{}{}", y, mo, d, h, mi, s, frac, self.zone())
    }
    /// strftime for %H %M %S %d %m %Y in this time's own offset.
    pub fn strftime(&self, f: &str) -> String {
        let (y, mo, d, h, mi, s, _) = self.parts();
        let mut o = String::new();
        let mut it = f.chars();
        while let Some(c) = it.next() {
            if c != '%' {
                o.push(c);
                continue;
            }
            match it.next() {
                Some('H') => o.push_str(&format!("{h:02}")),
                Some('M') => o.push_str(&format!("{mi:02}")),
                Some('S') => o.push_str(&format!("{s:02}")),
                Some('d') => o.push_str(&format!("{d:02}")),
                Some('m') => o.push_str(&format!("{mo:02}")),
                Some('Y') => o.push_str(&format!("{y:04}")),
                Some(x) => {
                    o.push('%');
                    o.push(x)
                }
                None => o.push('%'),
            }
        }
        o
    }
}

fn days_from_civil(y: i64, m: u32, d: u32) -> i64 {
    let y = if m <= 2 { y - 1 } else { y };
    let era = y.div_euclid(400);
    let yoe = y - era * 400;
    let mp = (m as i64 + 9) % 12;
    let doy = (153 * mp + 2) / 5 + d as i64 - 1;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    era * 146097 + doe - 719468
}

fn civil_from_days(z: i64) -> (i64, u32, u32) {
    let z = z + 719468;
    let era = z.div_euclid(146097);
    let doe = z - era * 146097;
    let yoe = (doe - doe / 1460 + doe / 36524 - doe / 146096) / 365;
    let y = yoe + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = (doy - (153 * mp + 2) / 5 + 1) as u32;
    let m = if mp < 10 { mp + 3 } else { mp - 9 } as u32;
    (if m <= 2 { y + 1 } else { y }, m, d)
}

fn digits(b: &[u8], i: usize, n: usize) -> Option<i64> {
    if i + n > b.len() {
        return None;
    }
    let mut v = 0i64;
    for &c in &b[i..i + n] {
        if !c.is_ascii_digit() {
            return None;
        }
        v = v * 10 + (c - b'0') as i64;
    }
    Some(v)
}

/// `parse_ts`: datetime.fromisoformat(s.replace("Z", "+00:00")), made aware with the local zone when naive.
pub fn parse_ts(t: &str) -> Option<Ts> {
    let b = t.replace('Z', "+00:00").into_bytes();
    // date: YYYY-MM-DD or YYYYMMDD
    let y = digits(&b, 0, 4)?;
    let (mo, d, mut i) = if b.get(4) == Some(&b'-') {
        if b.get(7) != Some(&b'-') {
            return None;
        }
        (digits(&b, 5, 2)?, digits(&b, 8, 2)?, 10)
    } else {
        (digits(&b, 4, 2)?, digits(&b, 6, 2)?, 8)
    };
    if !(1..=12).contains(&mo)
        || !(1..=31).contains(&d)
        || y < 1
        || civil_from_days(days_from_civil(y, mo as u32, d as u32)) != (y, mo as u32, d as u32)
    {
        return None;
    }
    let (mut h, mut mi, mut sec, mut us) = (0i64, 0i64, 0i64, 0i64);
    let mut off: Option<i64> = None;
    if i < b.len() {
        i += 1; // any one separator character
        h = digits(&b, i, 2)?;
        i += 2;
        let ext = b.get(i) == Some(&b':');
        let time_part = |i: &mut usize| -> Option<i64> {
            if ext {
                if b.get(*i) != Some(&b':') {
                    return None;
                }
                *i += 1;
            }
            let v = digits(&b, *i, 2)?;
            *i += 2;
            Some(v)
        };
        if i < b.len() && b[i] != b'+' && b[i] != b'-' {
            mi = time_part(&mut i)?;
            if i < b.len() && b[i] != b'+' && b[i] != b'-' && b[i] != b'.' && b[i] != b',' {
                sec = time_part(&mut i)?;
            }
            if i < b.len() && (b[i] == b'.' || b[i] == b',') {
                i += 1;
                let st = i;
                while i < b.len() && b[i].is_ascii_digit() {
                    i += 1;
                }
                if i == st {
                    return None;
                }
                let fr = std::str::from_utf8(&b[st..i]).ok()?;
                let six: String = format!("{:0<6}", &fr[..fr.len().min(6)]);
                us = six.parse().ok()?;
            }
        }
        if i < b.len() {
            let sign = match b[i] {
                b'+' => 1,
                b'-' => -1,
                _ => return None,
            };
            i += 1;
            let oh = digits(&b, i, 2)?;
            i += 2;
            let mut om = 0;
            let mut os = 0;
            if i < b.len() {
                if b[i] == b':' {
                    i += 1;
                }
                om = digits(&b, i, 2)?;
                i += 2;
                if i < b.len() {
                    if b[i] == b':' {
                        i += 1;
                    }
                    os = digits(&b, i, 2)?;
                    i += 2;
                }
            }
            if i != b.len() || oh > 23 || om > 59 || os > 59 {
                return None;
            }
            off = Some(sign * (oh * 3600 + om * 60 + os));
        }
    }
    if h > 23 || mi > 59 || sec > 59 {
        return None;
    }
    let naive_s = days_from_civil(y, mo as u32, d as u32) * 86400 + h * 3600 + mi * 60 + sec;
    let (utc_s, o) = match off {
        Some(o) => (naive_s - o, o as i32),
        None => {
            let guess = naive_s - local_offset(naive_s) as i64;
            let o = local_offset(guess);
            (naive_s - o as i64, o)
        }
    };
    Some(Ts { us: utc_s * 1_000_000 + us, off: o })
}

pub fn parse_v(v: &Value) -> Option<Ts> {
    match v {
        Value::String(t) => parse_ts(t),
        _ => None,
    }
}

pub fn now_iso() -> String {
    Ts::now().iso_ms()
}

pub fn mtime(p: &std::path::Path) -> Option<f64> {
    use std::os::unix::fs::MetadataExt;
    let m = std::fs::metadata(p).ok()?;
    Some(m.mtime() as f64 + m.mtime_nsec() as f64 / 1e9)
}

// ---- sha256 ----------------------------------------------------------------------------------------------------

const K: [u32; 64] = [
    0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5, 0xd807aa98,
    0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174, 0xe49b69c1, 0xefbe4786,
    0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da, 0x983e5152, 0xa831c66d, 0xb00327c8,
    0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967, 0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13,
    0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85, 0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819,
    0xd6990624, 0xf40e3585, 0x106aa070, 0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a,
    0x5b9cca4f, 0x682e6ff3, 0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7,
    0xc67178f2,
];

pub fn sha256_hex(data: &[u8]) -> String {
    let mut h: [u32; 8] =
        [0x6a09e667, 0xbb67ae85, 0x3c6ef372, 0xa54ff53a, 0x510e527f, 0x9b05688c, 0x1f83d9ab, 0x5be0cd19];
    let mut msg = data.to_vec();
    let bits = (data.len() as u64).wrapping_mul(8);
    msg.push(0x80);
    while msg.len() % 64 != 56 {
        msg.push(0);
    }
    msg.extend_from_slice(&bits.to_be_bytes());
    for chunk in msg.chunks(64) {
        let mut w = [0u32; 64];
        for i in 0..16 {
            w[i] = u32::from_be_bytes([chunk[4 * i], chunk[4 * i + 1], chunk[4 * i + 2], chunk[4 * i + 3]]);
        }
        for i in 16..64 {
            let s0 = w[i - 15].rotate_right(7) ^ w[i - 15].rotate_right(18) ^ (w[i - 15] >> 3);
            let s1 = w[i - 2].rotate_right(17) ^ w[i - 2].rotate_right(19) ^ (w[i - 2] >> 10);
            w[i] = w[i - 16].wrapping_add(s0).wrapping_add(w[i - 7]).wrapping_add(s1);
        }
        let mut a = h;
        for i in 0..64 {
            let s1 = a[4].rotate_right(6) ^ a[4].rotate_right(11) ^ a[4].rotate_right(25);
            let ch = (a[4] & a[5]) ^ (!a[4] & a[6]);
            let t1 = a[7].wrapping_add(s1).wrapping_add(ch).wrapping_add(K[i]).wrapping_add(w[i]);
            let s0 = a[0].rotate_right(2) ^ a[0].rotate_right(13) ^ a[0].rotate_right(22);
            let maj = (a[0] & a[1]) ^ (a[0] & a[2]) ^ (a[1] & a[2]);
            let t2 = s0.wrapping_add(maj);
            a = [t1.wrapping_add(t2), a[0], a[1], a[2], a[3].wrapping_add(t1), a[4], a[5], a[6]];
        }
        for i in 0..8 {
            h[i] = h[i].wrapping_add(a[i]);
        }
    }
    h.iter().map(|x| format!("{x:08x}")).collect()
}

/// ledger.sha256(text): None for None.
pub fn sha256_v(text: Option<&str>) -> Value {
    text.map(|t| Value::String(sha256_hex(t.as_bytes()))).unwrap_or(Value::Null)
}

pub fn home() -> std::path::PathBuf {
    std::env::var_os("HOME").map(Into::into).unwrap_or_else(|| "/".into())
}

/// os.path.expanduser for "~" and "~/..."
pub fn expanduser(p: &str) -> std::path::PathBuf {
    if p == "~" {
        home()
    } else if let Some(r) = p.strip_prefix("~/") {
        home().join(r)
    } else {
        p.into()
    }
}

/// os.path.abspath: absolute and normalised (no symlink resolution).
pub fn abspath(p: &std::path::Path) -> std::path::PathBuf {
    use std::path::Component;
    let base =
        if p.is_absolute() { p.to_path_buf() } else { std::env::current_dir().unwrap_or_else(|_| "/".into()).join(p) };
    let mut out = std::path::PathBuf::from("/");
    for c in base.components() {
        match c {
            Component::ParentDir => {
                out.pop();
            }
            Component::Normal(x) => out.push(x),
            _ => {}
        }
    }
    out
}

/// Python round() (half to even) to an integer.
pub fn pyround(x: f64) -> i64 {
    x.round_ties_even() as i64
}

/// `{**base, **extra}` for a JSON object.
pub fn with(base: &Value, extra: Vec<(&str, Value)>) -> Value {
    let mut m = base.as_object().cloned().unwrap_or_default();
    for (k, v) in extra {
        m.insert(k.into(), v);
    }
    Value::Object(m)
}

/// Clamp `secs` to a finite duration in `[lo, i32::MAX]` so `Duration::from_secs_f64` never panics.
pub fn finite_secs(secs: f64, lo: f64) -> f64 {
    if secs.is_finite() {
        secs.clamp(lo, i32::MAX as f64)
    } else {
        lo
    }
}

pub fn flock_retry(fd: libc::c_int, op: libc::c_int) -> bool {
    loop {
        if unsafe { libc::flock(fd, op) } == 0 {
            return true;
        }
        if io::Error::last_os_error().kind() != io::ErrorKind::Interrupted {
            return false;
        }
    }
}

pub fn poll_retry(pfd: &mut libc::pollfd, timeout_ms: i32) -> io::Result<i32> {
    let deadline =
        (timeout_ms > 0).then(|| std::time::Instant::now() + std::time::Duration::from_millis(timeout_ms as u64));
    loop {
        let ms = match deadline {
            Some(end) => {
                end.saturating_duration_since(std::time::Instant::now()).as_millis().min(i32::MAX as u128) as i32
            }
            None => timeout_ms,
        };
        let r = unsafe { libc::poll(pfd, 1, ms) };
        if r >= 0 {
            return Ok(r);
        }
        let e = io::Error::last_os_error();
        if e.kind() != io::ErrorKind::Interrupted {
            return Err(e);
        }
    }
}

/// HERDR_PLUGIN_CONTEXT_JSON as an object ({} when absent or not an object).
pub fn plugin_context() -> Value {
    match loads(&std::env::var("HERDR_PLUGIN_CONTEXT_JSON").unwrap_or_default()) {
        Some(v @ Value::Object(_)) => v,
        _ => Value::Object(Obj::new()),
    }
}

/// The self-pipe of `sleep_unless` (read end, write end), made once per process. `OnceLock` makes the creation
/// race-free when several threads sleep, and `get()` is a plain atomic load, so the signal handler can read it.
/// None when pipe2(2) failed (`sleep_unless` then falls back to short sleeps).
static WAKE: std::sync::OnceLock<Option<(libc::c_int, libc::c_int)>> = std::sync::OnceLock::new();

/// Called from a SIGTERM handler, on whichever thread got the signal: wakes `sleep_unless` (write(2) is
/// async-signal-safe). errno is saved and restored, so the interrupted code never sees the handler's value.
pub fn wake() {
    if let Some(Some((_, w))) = WAKE.get() {
        unsafe {
            let errno = libc::__errno_location();
            let saved = *errno;
            libc::write(*w, b"x".as_ptr() as *const libc::c_void, 1);
            *errno = saved;
        }
    }
}

/// Sleep up to `secs`, or until a signal handler sets `flag` and calls `wake()`. One poll(2) on a self-pipe per
/// wait instead of waking every 50–100 ms to look at the flag. The pipe exists before the flag is
/// checked, so a signal before the poll leaves it readable and the reaction stays immediate. The pipe is never
/// drained: that is correct only because `flag` stays set once a signal set it (every caller stops then). A flag
/// that could be cleared again would need a drain here, or every later poll would return at once.
pub fn sleep_unless(flag: &std::sync::atomic::AtomicBool, secs: f64) {
    use std::sync::atomic::Ordering;
    let deadline = std::time::Instant::now() + std::time::Duration::from_secs_f64(secs.max(0.0));
    let pipe = *WAKE.get_or_init(|| {
        let mut fds = [-1; 2];
        let made = unsafe { libc::pipe2(fds.as_mut_ptr(), libc::O_NONBLOCK | libc::O_CLOEXEC) } == 0;
        made.then_some((fds[0], fds[1]))
    });
    while !flag.load(Ordering::SeqCst) {
        let left = deadline.saturating_duration_since(std::time::Instant::now());
        if left.is_zero() {
            break;
        }
        let Some((rfd, _)) = pipe else {
            // No pipe: the old way, a short sleep and a look at the flag.
            std::thread::sleep(left.min(std::time::Duration::from_millis(50)));
            continue;
        };
        let mut p = libc::pollfd { fd: rfd, events: libc::POLLIN, revents: 0 };
        let ms = left.as_millis().clamp(1, i32::MAX as u128) as libc::c_int;
        unsafe {
            libc::poll(&mut p, 1, ms);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn sha() {
        assert_eq!(sha256_hex(b"p"), "148de9c5a7a44d19e56cd9ae1a554bf67847afb0c58f6e12fa29ac7ddfca9940");
        assert_eq!(sha256_hex(b""), "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855");
    }

    #[test]
    fn iso_roundtrip() {
        let t = parse_ts("2026-11-07T19:30:00.123Z").unwrap();
        assert_eq!(t.iso_ms(), "2026-11-07T19:30:00.123+00:00");
        assert_eq!(t.iso(), "2026-11-07T19:30:00.123000+00:00");
        let t = parse_ts("2026-11-07T16:30:00.5-03:00").unwrap();
        assert_eq!(t.iso_ms(), "2026-11-07T16:30:00.500-03:00");
        assert_eq!(t.us, parse_ts("2026-11-07T19:30:00.5Z").unwrap().us);
        assert!(parse_ts("x").is_none());
        assert_eq!(parse_ts("20261107T193000Z").unwrap().iso(), "2026-11-07T19:30:00+00:00");
        assert_eq!(parse_ts("2026-11-07T19:30:00+0300").unwrap().off, 3 * 3600);
        assert!(parse_ts("2026-02-31T00:00:00Z").is_none());
        assert!(parse_ts("2026-02-29T00:00:00Z").is_none());
        assert!(parse_ts("2024-02-29T00:00:00Z").is_some());
        assert!(parse_ts("0000-01-01T00:00:00Z").is_none());
        assert!(parse_ts("2026-11-07T00:00:00+99:99:99").is_none());
        assert!(parse_ts("2026-11-07T00:00:00+24:00").is_none());
    }

    #[test]
    fn python_json() {
        let v: Value = serde_json::from_str(r#"{"a": [1, 2.5, "é"], "b": {}, "c": []}"#).unwrap();
        assert_eq!(dumps(&v), r#"{"a": [1, 2.5, "\u00e9"], "b": {}, "c": []}"#);
        assert_eq!(dumps_utf8(&v), r#"{"a": [1, 2.5, "é"], "b": {}, "c": []}"#);
        assert_eq!(dumps_indent(&v, 1), "{\n \"a\": [\n  1,\n  2.5,\n  \"\\u00e9\"\n ],\n \"b\": {},\n \"c\": []\n}");
    }

    #[test]
    fn lenient_json_nulls_what_f64_cannot_hold() {
        let big = format!("1{}", "0".repeat(400));
        let doc =
            format!(r#"{{"a": {big}, "b": -{big}, "c": 1e400, "d": NaN, "e": -Infinity, "f": 20, "g": "1e400 NaN"}}"#);
        assert!(loads(&doc).is_none());
        let v = loads_lenient(&doc).unwrap();
        for k in ["a", "b", "c", "d", "e"] {
            assert!(v[k].is_null(), "{k}");
        }
        assert_eq!((v["f"].as_i64(), v["g"].as_str()), (Some(20), Some("1e400 NaN")));
        assert_eq!(loads_lenient(r#"{"s": "a\"b", "n": 1.5e3}"#).unwrap()["n"].as_f64(), Some(1500.0));
        assert!(loads_lenient("{not json").is_none());
        for bad in ["-", "1.2.3", "1e", "1-2", "01", "1.", ".5", "+1", "1e+", "-Infinityx"] {
            assert!(loads_lenient(&format!(r#"{{"x": {bad}, "y": 1e400}}"#)).is_none(), "{bad}");
        }
        let digits = |n: usize| format!("1{}", "0".repeat(n - 1));
        assert!(loads_lenient(&format!(r#"{{"x": {}, "y": NaN}}"#, digits(4300))).is_some());
        assert!(loads_lenient(&format!(r#"{{"x": -{}, "y": NaN}}"#, digits(4301))).is_none());
        assert!(loads_lenient(&format!(r#"{{"x": {}e0, "y": NaN}}"#, digits(5000))).is_some()); // a float: no limit
        for good in ["0", "-0", "1.5e-3", "-12E+2", "1e400", "-1e400"] {
            assert!(json_number(good.as_bytes()), "{good}");
        }
        assert!(loads_lenient("{é: NaN, \"k\": 1e400}").is_none()); // stray non-ASCII outside a string: no panic
        assert!(loads_lenient(r#"{"x": "unterminated"#).is_none());
    }

    #[test]
    fn os_reason_is_strerror() {
        let e = std::io::Error::from_raw_os_error(libc::ENOTDIR);
        assert_eq!(os_reason(&e), "Not a directory");
    }

    #[test]
    fn misc() {
        assert_eq!(thousands(1234567), "1,234,567");
        assert_eq!(pyround(2.5), 2);
        assert_eq!(pyrepr_str("Bad Name!"), "'Bad Name!'");
    }
}
