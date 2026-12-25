// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

//! The one `log` backend both daemons install: each record goes to stderr as
//! `<N>message`, the sd-daemon priority prefix journald strips into the
//! entry's PRIORITY (`SyslogLevelPrefix=`, on by default), so the journal line
//! is the bare `event=` message.
//!
//! The audio threads log here too, so a line below error level never waits for
//! journald: with the socket's buffer full the line is lost, and the next line
//! that goes out carries the count. An error line waits, because it can be the
//! last one before a fatal exit. See ADR-0517.

use std::cell::RefCell;
use std::fs::File;
use std::io::{self, Write};
use std::mem::ManuallyDrop;
use std::os::fd::{FromRawFd, RawFd};
use std::sync::atomic::{AtomicU64, Ordering};

use log::{Level, LevelFilter, Log, Metadata, Record};

struct JournalLogger {
    fd: RawFd,
    lost: AtomicU64,
}

static LOGGER: JournalLogger = JournalLogger {
    fd: libc::STDERR_FILENO,
    lost: AtomicU64::new(0),
};

thread_local! {
    /// Wider than any `event=` line that an audio thread logs, and allocated by
    /// the thread's first line, before its audio loop starts.
    static LINE: RefCell<String> = RefCell::new(String::with_capacity(2048));
}

/// Install the journal logger at `level`. A second call is a no-op.
pub fn init_logging(level: LevelFilter) {
    if log::set_logger(&LOGGER).is_ok() {
        log::set_max_level(level);
    }
}

/// sd-daemon(3) priority for a `log` level.
fn priority(level: Level) -> u8 {
    match level {
        Level::Error => 3,
        Level::Warn => 4,
        Level::Info => 6,
        Level::Debug | Level::Trace => 7,
    }
}

fn render(line: &mut String, lost: u64, record: &Record<'_>) {
    use std::fmt::Write as _;
    line.clear();
    if lost > 0 {
        let warn = priority(Level::Warn);
        let _ = writeln!(line, "<{warn}>event=journal.lines_lost count={lost}");
    }
    let _ = writeln!(line, "<{}>{}", priority(record.level()), record.args());
}

impl JournalLogger {
    /// Whether the whole of `line` went out.
    fn write(&self, level: Level, line: &str) -> bool {
        if level > Level::Error {
            // SAFETY: the pointer and the length are those of `line`.
            let sent = unsafe {
                libc::send(
                    self.fd,
                    line.as_ptr().cast(),
                    line.len(),
                    libc::MSG_DONTWAIT,
                )
            };
            if sent >= 0 {
                return sent as usize == line.len();
            }
            if io::Error::last_os_error().raw_os_error() != Some(libc::ENOTSOCK) {
                return false;
            }
        }
        // SAFETY: `ManuallyDrop` leaves the borrowed descriptor open.
        let mut out = ManuallyDrop::new(unsafe { File::from_raw_fd(self.fd) });
        out.write_all(line.as_bytes()).is_ok()
    }
}

impl Log for JournalLogger {
    fn enabled(&self, metadata: &Metadata<'_>) -> bool {
        metadata.level() <= log::max_level()
    }

    /// One system call per record, from a reused per-thread buffer and with no
    /// lock.
    fn log(&self, record: &Record<'_>) {
        if !self.enabled(record.metadata()) {
            return;
        }
        LINE.with(|cell| {
            let mut line = cell.borrow_mut();
            let lost = self.lost.swap(0, Ordering::Relaxed);
            render(&mut line, lost, record);
            if !self.write(record.level(), &line) {
                self.lost.fetch_add(lost + 1, Ordering::Relaxed);
            }
        });
    }

    fn flush(&self) {}
}

#[cfg(test)]
mod tests {
    use super::*;

    #[cfg(target_os = "linux")]
    fn log_line(logger: &JournalLogger, level: Level, message: &str) {
        logger.log(
            &Record::builder()
                .level(level)
                .args(format_args!("{message}"))
                .build(),
        );
    }

    /// Linux only: macOS ignores `MSG_DONTWAIT` on a send.
    #[cfg(target_os = "linux")]
    #[test]
    fn a_full_journal_socket_loses_and_counts_info_lines_but_never_an_error_line() {
        use std::io::{BufRead, BufReader};
        use std::os::fd::AsRawFd;
        use std::os::unix::net::UnixStream;
        use std::time::Duration;

        log::set_max_level(LevelFilter::Info);
        let (stderr, journald) = UnixStream::pair().unwrap();
        let logger = JournalLogger {
            fd: stderr.as_raw_fd(),
            lost: AtomicU64::new(0),
        };
        // A blocking write hangs here: nobody reads yet.
        let mut logged = 0;
        while logger.lost.load(Ordering::Relaxed) < 3 {
            log_line(&logger, Level::Info, "event=test.info");
            logged += 1;
        }

        let mut lines = BufReader::new(journald).lines().map(Result::unwrap);
        let delivered = std::thread::scope(|scope| {
            let error = scope.spawn(|| log_line(&logger, Level::Error, "event=test.error"));
            std::thread::sleep(Duration::from_millis(50));
            assert!(
                !error.is_finished(),
                "an error line must wait for the reader"
            );
            lines
                .by_ref()
                .take_while(|line| line != "<4>event=journal.lines_lost count=3")
                .count()
        });
        assert_eq!(delivered, logged - 3);
        assert_eq!(lines.next().unwrap(), "<3>event=test.error");
        assert_eq!(logger.lost.load(Ordering::Relaxed), 0);
    }

    #[test]
    fn each_level_carries_its_journal_priority() {
        for (level, prefix) in [
            (Level::Error, "<3>"),
            (Level::Warn, "<4>"),
            (Level::Info, "<6>"),
            (Level::Debug, "<7>"),
        ] {
            let mut line = String::new();
            render(
                &mut line,
                0,
                &Record::builder()
                    .level(level)
                    .args(format_args!("event=test.edge n=1"))
                    .build(),
            );
            assert_eq!(line, format!("{prefix}event=test.edge n=1\n"));
        }
    }
}
