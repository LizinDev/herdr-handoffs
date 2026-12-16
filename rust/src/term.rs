//! A minimal full-screen terminal for the board (what curses did in the Python package): alternate screen, raw
//! input with a timeout, arrow keys, bold/reverse/dim attributes. Restored on drop and around the pager.
use std::io::Write;

pub enum Key {
    Char(char),
    Up,
    Down,
    Enter,
    Esc,
    None,
}

pub struct Term {
    orig: libc::termios,
    active: bool,
    out: String,
}

fn tty_ok() -> bool {
    unsafe { libc::isatty(0) == 1 && libc::isatty(1) == 1 }
}

impl Term {
    pub fn open() -> Option<Term> {
        if !tty_ok() {
            return None;
        }
        let mut orig: libc::termios = unsafe { std::mem::zeroed() };
        if unsafe { libc::tcgetattr(0, &mut orig) } != 0 {
            return None;
        }
        let mut t = Term { orig, active: false, out: String::new() };
        t.resume();
        Some(t)
    }

    pub fn resume(&mut self) {
        let mut raw = self.orig;
        raw.c_lflag &= !(libc::ICANON | libc::ECHO | libc::ISIG | libc::IEXTEN);
        raw.c_iflag &= !(libc::IXON | libc::ICRNL);
        raw.c_cc[libc::VMIN] = 1;
        raw.c_cc[libc::VTIME] = 0;
        unsafe {
            libc::tcsetattr(0, libc::TCSANOW, &raw);
        }
        let _ = std::io::stdout().write_all(b"\x1b[?1049h\x1b[?25l");
        let _ = std::io::stdout().flush();
        self.active = true;
    }

    pub fn suspend(&mut self) {
        if !self.active {
            return;
        }
        let _ = std::io::stdout().write_all(b"\x1b[0m\x1b[?25h\x1b[?1049l");
        let _ = std::io::stdout().flush();
        unsafe {
            libc::tcsetattr(0, libc::TCSANOW, &self.orig);
        }
        self.active = false;
    }

    /// (rows, columns)
    pub fn size(&self) -> (usize, usize) {
        let mut ws: libc::winsize = unsafe { std::mem::zeroed() };
        if unsafe { libc::ioctl(1, libc::TIOCGWINSZ, &mut ws) } == 0 && ws.ws_row > 0 && ws.ws_col > 0 {
            (ws.ws_row as usize, ws.ws_col as usize)
        } else {
            (24, 80)
        }
    }

    pub fn clear(&mut self) {
        self.out.push_str("\x1b[H\x1b[2J");
    }

    /// Write `text` at row `y` with SGR attributes (1 bold, 2 dim, 7 reverse).
    pub fn put(&mut self, y: usize, text: &str, attrs: &[u8]) {
        self.out.push_str(&format!("\x1b[{};1H", y + 1));
        if !attrs.is_empty() {
            let a: Vec<String> = attrs.iter().map(|x| x.to_string()).collect();
            self.out.push_str(&format!("\x1b[{}m", a.join(";")));
        }
        self.out.push_str(&crate::display::plain_text(text));
        self.out.push_str("\x1b[0m\x1b[K");
    }

    pub fn flush(&mut self) {
        let _ = std::io::stdout().write_all(self.out.as_bytes());
        self.out.clear();
        let _ = std::io::stdout().flush();
    }

    fn read_byte(&self, timeout_ms: i32) -> std::io::Result<Option<u8>> {
        let mut pfd = libc::pollfd { fd: 0, events: libc::POLLIN, revents: 0 };
        let ready = crate::util::poll_retry(&mut pfd, timeout_ms)?;
        if ready == 0 {
            return Ok(None);
        }
        if pfd.revents & libc::POLLIN == 0
            && pfd.revents & (libc::POLLHUP | libc::POLLERR | libc::POLLNVAL) != 0
        {
            return Err(std::io::ErrorKind::UnexpectedEof.into());
        }
        let mut b = [0u8; 1];
        loop {
            let n = unsafe { libc::read(0, b.as_mut_ptr() as *mut libc::c_void, 1) };
            if n == 1 {
                return Ok(Some(b[0]));
            }
            if n == 0 {
                return Err(std::io::ErrorKind::UnexpectedEof.into());
            }
            let e = std::io::Error::last_os_error();
            if e.kind() != std::io::ErrorKind::Interrupted {
                return Err(e);
            }
        }
    }

    /// One key within `timeout_ms` (Key::None on timeout). ESC alone is told from a sequence after 25 ms.
    pub fn key(&self, timeout_ms: i32) -> Key {
        let b = match self.read_byte(timeout_ms) {
            Ok(Some(b)) => b,
            Ok(None) => return Key::None,
            Err(e) if e.kind() == std::io::ErrorKind::Interrupted => return Key::None,
            Err(_) => return Key::Esc,
        };
        match b {
            3 => Key::Esc,
            0x1b => match self.read_byte(25) {
                Ok(Some(b'[' | b'O')) => {
                    let mut first = true;
                    loop {
                        match self.read_byte(25) {
                            Ok(Some(b'A')) if first => break Key::Up,
                            Ok(Some(b'B')) if first => break Key::Down,
                            Ok(Some(0x20..=0x3f)) => first = false,
                            _ => break Key::None,
                        }
                    }
                }
                Ok(None) | Err(_) => Key::Esc,
                _ => Key::None,
            },
            b'\r' | b'\n' => Key::Enter,
            b if b.is_ascii() => Key::Char(b as char),
            _ => Key::None,
        }
    }

    /// The question on the last row; true only for y/Y.
    pub fn confirm(&mut self, question: &str) -> bool {
        let (h, w) = self.size();
        let q = crate::util::cut(&format!("{question} [y/N] "), w.saturating_sub(1));
        self.put(h.saturating_sub(1), &q, &[1]);
        self.flush();
        matches!(self.key(-1), Key::Char('y') | Key::Char('Y'))
    }
}

impl Drop for Term {
    fn drop(&mut self) {
        self.suspend();
    }
}
