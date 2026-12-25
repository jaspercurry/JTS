# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Log flight recorder.

Keeps the last N DEBUG+ log records per daemon in a bounded in-RAM ring (not SD
writes) and dumps them to the journal (tagged ``event=flightrec.dump``) on a
WARNING/ERROR record or an explicit :func:`dump` (the "flag that" voice tool, or
``systemctl kill -s USR1 jasper-voice``).

The logger level is decoupled from the journal level:

* the ``jasper`` logger runs at DEBUG, so DEBUG records exist;
* the live journal ``StreamHandler`` stays at INFO, so DEBUG never hits the SD
  card unless the :mod:`jasper.platform.debug_mode` toggle lowers *this* handler;
* :class:`RingFlushHandler` at DEBUG buffers everything and writes to a separate
  dump stream only on flush.

Off via ``JASPER_FLIGHT_RECORDER=disabled``; the debug toggle still works.
"""
from __future__ import annotations

import collections
import logging
import os
import signal
import sys
import time

from jasper.platform import debug_mode
from jasper.platform.logging_setup import REDACTING_FILTER

logger = logging.getLogger("jasper.flight_recorder")

DEFAULT_CAPACITY = 1000  # stores formatted lines (~0.3 KB) -> ~0.3 MB/daemon
FLUSH_LEVEL = logging.WARNING
# Minimum gap between two AUTOMATIC dumps from the same WARNING+ call site; the
# flush cursor bounds how MUCH each dump writes. Without both, one chronic warning
# fills the journal with replays. Explicit dumps are never rate-limited.
AUTO_FLUSH_MIN_INTERVAL_SEC = 21600.0
# Cap on tracked signatures; over it the map is aged and, failing that, reset. It
# binds only when a daemon logs WARNING+ from a great many call sites.
_AUTO_FLUSH_SIG_MAX = 512
_FLIGHTREC_FORMAT = "%(asctime)s flightrec %(levelname)s %(name)s: %(message)s"

_ring: "RingFlushHandler | None" = None


class RingFlushHandler(logging.Handler):
    """A bounded ring of recent *formatted log lines*, written to ``dump_stream``
    only when a WARNING+ record passes through or on :meth:`flush_buffer`.

    Only the formatted string is kept, so the ring can never pin a large object
    passed as a log arg. Unlike stdlib ``MemoryHandler`` it never flushes on
    capacity (the ``deque`` drops the oldest) and its dump target is a plain
    stream, not an INFO-filtered handler that would drop the DEBUG lines.

    A flush moves a cursor and never empties the ring: an AUTOMATIC dump writes
    only the lines since the previous dump, an explicit one replays the whole
    ring, and both advance the cursor. Line and sequence live in ONE deque as a
    tuple, so a signal landing between two appends cannot leave them out of step.
    """

    def __init__(self, capacity: int, dump_stream) -> None:
        super().__init__(level=logging.DEBUG)
        self.buffer: collections.deque = collections.deque(maxlen=capacity)
        self.dump_stream = dump_stream
        self.setFormatter(logging.Formatter(_FLIGHTREC_FORMAT))
        # Redacts at capture, so the ring is clean whatever order this and
        # configure_logging run in.
        self.addFilter(REDACTING_FILTER)
        self._dumping = False
        self._seq = 0
        # Newest sequence number already written out.
        self._flush_cursor = 0
        # Monotonic time of the last auto-flush per WARNING+ signature.
        self._last_auto_flush: dict[str, float] = {}

    def emit(self, record: logging.LogRecord) -> None:
        if self._dumping:
            return  # don't re-buffer anything emitted during a dump
        try:
            line = self.format(record)  # store the formatted string, not the record
        except Exception:  # noqa: BLE001  # pragma: no cover - defensive; never crash the caller
            return
        self._seq += 1
        self.buffer.append((self._seq, line))
        if record.levelno >= FLUSH_LEVEL and self._auto_flush_due(record):
            reason = "auto:" + record.levelname.lower()
            self.flush_buffer(reason, since_last_flush=True)

    def _auto_flush_due(self, record: logging.LogRecord) -> bool:
        """Whether this WARNING+ record may trigger an automatic dump.

        Keyed on the record's origin, so one chronic warning cannot starve every
        other one of its first dump. `log_event` renders every field VALUE into
        the message, so its records are keyed on `jasper_event`. Every other
        record is keyed on its call site, which keeps message text (it may have
        carried a secret) out of a key this dict retains for the process lifetime.
        """
        call_site = f"{record.pathname}:{record.lineno}"
        origin = getattr(record, "jasper_event", None) or call_site
        sig = f"{record.name}:{origin}"
        now = time.monotonic()
        last = self._last_auto_flush.get(sig)
        if last is not None and now - last < AUTO_FLUSH_MIN_INTERVAL_SEC:
            return False
        if len(self._last_auto_flush) >= _AUTO_FLUSH_SIG_MAX:
            cutoff = now - AUTO_FLUSH_MIN_INTERVAL_SEC
            self._last_auto_flush = {
                k: v for k, v in self._last_auto_flush.items() if v >= cutoff
            }
            if len(self._last_auto_flush) >= _AUTO_FLUSH_SIG_MAX:
                # Nothing aged out: start over rather than rebuild an oversized
                # dict on every record.
                self._last_auto_flush.clear()
        self._last_auto_flush[sig] = now
        return True

    def flush_buffer(self, reason: str, *, since_last_flush: bool = False) -> int:
        """Write buffered lines to the dump stream; returns how many.
        ``since_last_flush`` writes only what no earlier flush carried. A dump must
        never crash the daemon it's recording."""
        self.acquire()
        try:
            if self._dumping:
                return 0
            entries = list(self.buffer)
            if since_last_flush:
                entries = [e for e in entries if e[0] > self._flush_cursor]
            if not entries:
                return 0
            self._flush_cursor = self.buffer[-1][0]
            lines = [line for _, line in entries]
            self._dumping = True
            n = len(lines)
            try:
                self.dump_stream.write(
                    f"flightrec event=flightrec.dump reason={reason} records={n}\n"
                )
                for line in lines:
                    self.dump_stream.write(line + "\n")
                self.dump_stream.write(
                    f"flightrec event=flightrec.dump.end reason={reason} records={n}\n"
                )
                self.dump_stream.flush()
            except Exception:  # noqa: BLE001  # pragma: no cover - defensive
                pass
            finally:
                self._dumping = False
            return n
        finally:
            self.release()


def _disabled() -> bool:
    return os.environ.get("JASPER_FLIGHT_RECORDER", "").strip().lower() == "disabled"


def _install_sigusr1() -> None:
    # signal.signal only works on the main thread; a daemon installing from a
    # worker thread silently skips it.
    try:
        signal.signal(signal.SIGUSR1, lambda *_: dump("signal"))
    except (ValueError, OSError):  # pragma: no cover - non-main-thread
        pass


def install(
    subsystem: str, *, capacity: int = DEFAULT_CAPACITY, dump_stream=None,
) -> bool:
    """Install the flight recorder for a daemon, right after
    ``logging_setup.configure_logging``. Returns False if disabled by env."""
    global _ring
    # UNCONDITIONALLY: an unhandled SIGUSR1 terminates the process, so a disabled
    # recorder must still survive the operator's `systemctl kill -s USR1`.
    _install_sigusr1()
    if _disabled():
        debug_mode.apply_for(subsystem)  # the toggle works without the ring
        logger.info("flight recorder: disabled via JASPER_FLIGHT_RECORDER")
        return False
    debug_mode.set_console_debug(False)  # pin journal at INFO — keep DEBUG off the SD card
    jasper_logger = logging.getLogger("jasper")
    jasper_logger.setLevel(logging.DEBUG)  # records exist for the ring
    # With the logger at DEBUG, `logger.isEnabledFor(DEBUG)` is always True for
    # jasper.*, so a per-frame `logger.debug(...)` on a hot audio path is not free:
    # it builds a record and the ring runs a redaction pass over it. Keep hot-loop
    # logging coarser than DEBUG, or rate-limit it.
    if _ring is not None:
        jasper_logger.removeHandler(_ring)
    _ring = RingFlushHandler(capacity, dump_stream or sys.stderr)
    jasper_logger.addHandler(_ring)
    try:
        debug_mode.apply_for(subsystem)
    except Exception:  # noqa: BLE001  # pragma: no cover - defensive; startup must survive
        pass
    logger.info(
        "flight recorder: installed for %s (ring=%d records; "
        "dump -> journal on WARNING+/flag/signal)",
        subsystem, capacity,
    )
    return True


def dump(reason: str = "manual") -> int:
    """Explicitly flush the ring to the journal. No-op (0) if not installed."""
    if _ring is None:
        return 0
    try:
        return _ring.flush_buffer(reason)
    except Exception:  # noqa: BLE001  # pragma: no cover - defensive
        return 0
