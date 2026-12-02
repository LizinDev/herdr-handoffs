//! The three error kinds the CLI reports as `handoffs <cmd>: <message>` with exit 1 (ActionError, HerdrError,
//! LedgerError in the Python package).
use std::fmt;

#[derive(Debug, Clone)]
pub enum Error {
    Action(String),
    /// A failed Herdr call. `code` is the server's error code when it answered with one; None = state unknown.
    Herdr {
        msg: String,
        code: Option<String>,
    },
    Ledger(String),
}

impl fmt::Display for Error {
    fn fmt(&self, f: &mut fmt::Formatter) -> fmt::Result {
        match self {
            Error::Action(m) | Error::Ledger(m) => f.write_str(m),
            Error::Herdr { msg, .. } => f.write_str(msg),
        }
    }
}

pub type Result<T> = std::result::Result<T, Error>;

pub fn action<T>(m: impl Into<String>) -> Result<T> {
    Err(Error::Action(m.into()))
}
