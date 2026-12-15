// SPDX-FileCopyrightText: 2026 Jasper Curry
//
// SPDX-License-Identifier: Apache-2.0

//! The one `log` backend both daemons install: each record goes to stderr as
//! `<N>message`, the sd-daemon priority prefix journald strips into the
//! entry's PRIORITY (`SyslogLevelPrefix=`, on by default), so the journal line
//! is the bare `event=` message.

use std::cell::RefCell;
use std::io::Write;

use log::{Level, LevelFilter, Log, Metadata, Record};

struct JournalLogger;

static LOGGER: JournalLogger = JournalLogger;

thread_local! {
    static LINE: RefCell<String> = const { RefCell::new(String::new()) };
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

fn render(line: &mut String, record: &Record<'_>) {
    use std::fmt::Write as _;
    line.clear();
    let _ = writeln!(line, "<{}>{}", priority(record.level()), record.args());
}

impl Log for JournalLogger {
    fn enabled(&self, metadata: &Metadata<'_>) -> bool {
        metadata.level() <= log::max_level()
    }

    /// One `write(2)` per line from a reused per-thread buffer: an audio thread
    /// that logs an edge allocates only when a line outgrows the buffer.
    fn log(&self, record: &Record<'_>) {
        if !self.enabled(record.metadata()) {
            return;
        }
        LINE.with(|cell| {
            let mut line = cell.borrow_mut();
            render(&mut line, record);
            let _ = std::io::stderr().lock().write_all(line.as_bytes());
        });
    }

    fn flush(&self) {}
}

#[cfg(test)]
mod tests {
    use super::*;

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
                &Record::builder()
                    .level(level)
                    .args(format_args!("event=test.edge n=1"))
                    .build(),
            );
            assert_eq!(line, format!("{prefix}event=test.edge n=1\n"));
        }
    }
}
