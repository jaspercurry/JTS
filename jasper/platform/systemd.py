# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""systemd socket-activation + idle-shutdown for setup wizards.

systemd binds the port(s) and hands the fds over via LISTEN_FDS / LISTEN_PID; we adopt
them without re-binding. After DEFAULT_IDLE_SHUTDOWN_SEC (600 s) with no request in flight
and no hold outstanding, the process exits and the next request re-activates it
(~300-800 ms cold start; saves ~60-90 MB Pss across the wizard processes).

Background work must hold the tracker (`IdleShutdownTracker.hold()`). Inbound requests are
the only other activity this module observes, so work a request STARTS but does not await
(the correction wizard's capture session, whose traffic is all OUTBOUND) looks like an
abandoned tab and the process would exit under it.

Unit requirements:
  - Accept=no in the .socket unit (one daemon per .socket).
  - Type=notify in the .service unit; ``notify_ready()`` must be called after
    the listener is up so nginx's proxy queues unblock.
  - No Restart=always (it would defeat idle-exit); Restart=on-failure.
  - No WatchdogSec=: no heartbeat here proves the serve loops progress
    (ADR-0487 decision 5).
"""
from __future__ import annotations

import contextlib
import logging
import os
import select
import socket
import sys
import threading
import time
from collections.abc import Iterator
from http.server import ThreadingHTTPServer

from jasper.platform.log_event import log_event

logger = logging.getLogger(__name__)

# Per sd_listen_fds(3) — fds passed by systemd start at 3.
SD_LISTEN_FDS_START = 3

# Setup wizards see bursts of activity (an OAuth flow takes ~2 min), then go cold for
# weeks.
DEFAULT_IDLE_SHUTDOWN_SEC = 600.0

DEFAULT_IDLE_POLL_SEC = 15.0

# How often a held-open idle exit may be reported. The poll runs every ~15 s, so an
# unlimited line would spam the journal for a long measurement session; a LEAKED hold makes
# the process immortal and forfeits the memory that idle exit returns, so it must not be
# invisible either.
DEFERRED_EXIT_LOG_PERIOD_SEC = 300.0

# Past this much CONTINUOUS busy time with nothing inbound, a hold is reported at WARNING:
# no legitimate work runs this long, so the process is stuck and cannot idle-exit. Twice
# `session_volume_plan.MAX_WALL_CLOCK_CEILING_S` (3600 s, the cap on correction-web's
# capture session), because a hold may stand a little past that cap through its terminal
# drain. Nothing reaps the process: `correction_runtime.run_async` fails closed, so a
# terminal response never releases measurement ownership while the graph/volume finalizer
# can still mutate the speaker.
HOLD_LEAK_WARN_AFTER_SEC = 7200.0


def adopt_systemd_sockets() -> list[socket.socket]:
    """Sockets handed off by systemd, or [] if not activated.

    In the order of the .socket unit's ListenStream= lines; use getsockname() to tell ports
    apart. The LISTEN_PID check avoids claiming fds inherited from a parent.
    """
    pid_str = os.environ.get("LISTEN_PID")
    fds_str = os.environ.get("LISTEN_FDS")
    if not pid_str or not fds_str:
        return []
    try:
        if int(pid_str) != os.getpid():
            return []
        n = int(fds_str)
    except ValueError:
        return []
    sockets: list[socket.socket] = []
    for i in range(n):
        # fromfd() dups the fd; systemd keeps the original.
        s = socket.fromfd(
            SD_LISTEN_FDS_START + i, socket.AF_INET, socket.SOCK_STREAM,
        )
        sockets.append(s)
    return sockets


_REQUEST_FAILED = (
    b"HTTP/1.0 500 Internal Server Error\r\n"
    b"Content-Length: 0\r\n"
    b"Connection: close\r\n\r\n"
)


class _WizardHTTPServer(ThreadingHTTPServer):
    def handle_error(self, request, client_address) -> None:
        """Answer 500 and log one event, where socketserver would print to stderr and drop
        the connection. A hung-up client is no event."""
        exc = sys.exc_info()[1]
        if not isinstance(exc, (BrokenPipeError, ConnectionResetError)):
            log_event(
                logger,
                "web.request_failed",
                level=logging.ERROR,
                exc_info=True,
                error=type(exc).__name__,
            )
        with contextlib.suppress(OSError):
            request.sendall(_REQUEST_FAILED)


def make_http_server(target, handler_cls) -> ThreadingHTTPServer:
    """``target`` is a ``(host, port)`` tuple or a pre-bound socket (systemd handoff)."""
    if isinstance(target, socket.socket):
        srv = _WizardHTTPServer(("", 0), handler_cls, bind_and_activate=False)
        srv.socket = target
        srv.server_address = target.getsockname()
        return srv
    if isinstance(target, tuple) and len(target) == 2:
        return _WizardHTTPServer(target, handler_cls)
    raise TypeError(
        f"make_http_server: target must be socket or (host, port) tuple; "
        f"got {type(target).__name__}"
    )


def drain_unclaimed_listeners(
    sockets: list[socket.socket],
) -> threading.Thread | None:
    """Accept-and-close on inherited listeners no wizard serves.

    The static .socket units bind every port a tier COULD host, while jasper.web.__main__
    serves only the wizards this tier's capabilities grant. A connection to an ungranted
    port would sit in the backlog, so nginx waits out proxy_read_timeout, and it keeps
    systemd's copy of the fd readable, so the daemon idle-exits and systemd re-triggers it
    at once, forever.

    Closing our own fd does NOT fix that: systemd still holds the original, so the queued
    connection survives the close (measured). Accepting and closing empties the backlog, and
    nginx answers 502 at once.

    Does NOT touch the idle tracker: a refused connection is not activity.
    """
    if not sockets:
        return None
    thread = threading.Thread(
        target=_drain_forever,
        args=(list(sockets),),
        name="jasper-web-drain",
        daemon=True,
    )
    thread.start()
    return thread


def _drain_forever(sockets: list[socket.socket]) -> None:
    while True:
        try:
            ready, _, _ = select.select(sockets, [], [])
        except (OSError, ValueError):
            return  # a socket was closed under us; the process is going away
        for sock in ready:
            try:
                conn, _ = sock.accept()
            except OSError:
                continue
            try:
                # The close IS the refusal: nothing may run before it, or a
                # raise there leaves the client hanging on a leaked fd.
                conn.close()
                port = sock.getsockname()[1]
            except OSError:
                continue
            logger.info(
                "jasper-web refused a connection on unserved port %d "
                "(no capability grants this wizard on this tier)",
                port,
            )


def _notify(message: str) -> None:
    """Send a datagram to NOTIFY_SOCKET. No-op if unset."""
    addr = os.environ.get("NOTIFY_SOCKET")
    if not addr:
        return
    if addr.startswith("@"):
        addr = "\0" + addr[1:]  # abstract namespace
    s = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM)
    try:
        s.sendto(message.encode("utf-8"), addr)
    except OSError:
        pass
    finally:
        s.close()


def notify_ready() -> None:
    """Required for Type=notify units."""
    _notify("READY=1")


def notify_stopping() -> None:
    _notify("STOPPING=1")


def notify_watchdog() -> None:
    _notify("WATCHDOG=1")


def notify_extend_timeout(seconds: float) -> None:
    """Keep the current start or stop phase alive `seconds` more from now."""
    _notify(f"EXTEND_TIMEOUT_USEC={int(seconds * 1_000_000)}")


class IdleShutdownTracker:
    """Exits the process when nothing has been active for the idle threshold.

    Usage::

        tracker = IdleShutdownTracker()
        install_request_idle_bump(MyHandler, tracker)
        tracker.start()
        # ... server.serve_forever()

    `os._exit`, not `sys.exit`: on the timer thread SystemExit ends that thread alone, and
    the process must be gone so systemd's .socket can rearm.
    """

    def __init__(
        self,
        idle_threshold_sec: float = DEFAULT_IDLE_SHUTDOWN_SEC,
        poll_sec: float = DEFAULT_IDLE_POLL_SEC,
    ) -> None:
        self._lock = threading.Lock()
        self._last_request = time.monotonic()
        self._active_requests = 0
        # Labels of the outstanding holds, for the log line ONLY: the busy decision reads
        # _active_requests, which every hold also takes.
        self._holds: dict[str, int] = {}
        self._deferred_logged_at: float | None = None
        # Monotonic epoch of the CURRENT busy stretch. Not per-label: a stretch that never
        # ends is the leak whichever label owns it.
        self._busy_since: float | None = None
        self._idle_threshold = idle_threshold_sec
        self._poll_sec = poll_sec
        self._stopped = False
        self._thread = threading.Thread(
            target=self._run, name="jasper-web-idle", daemon=True,
        )

    def start(self) -> None:
        """No-op if already started."""
        if not self._thread.is_alive():
            self._thread.start()

    def bump(self) -> None:
        """Reset the idle counter."""
        with self._lock:
            self._last_request = time.monotonic()

    def _take_busy_locked(self) -> None:
        """Take one busy token. Caller holds ``self._lock``. Requests and holds share this,
        so the counter and its epoch cannot disagree."""
        if self._active_requests == 0:
            self._busy_since = time.monotonic()
        self._active_requests += 1
        self._last_request = time.monotonic()

    def _drop_busy_locked(self) -> None:
        """Release one busy token and begin a fresh idle interval. Caller holds
        ``self._lock``."""
        self._active_requests = max(0, self._active_requests - 1)
        if self._active_requests == 0:
            self._busy_since = None
        self._last_request = time.monotonic()

    def request_started(self) -> None:
        """Mark one parsed request active, before its route handler runs."""
        with self._lock:
            self._take_busy_locked()

    def request_finished(self) -> None:
        with self._lock:
            self._drop_busy_locked()

    @contextlib.contextmanager
    def hold(self, label: str = "") -> Iterator[None]:
        """Keep the process alive across background work that serves no request.

        Takes the SAME ``_active_requests`` counter an in-flight request takes. ``label``
        appears in the deferred-exit log line and never affects the decision.

        Entering on one thread and exiting on another is supported. When the starter may
        finish first, take the hold BEFORE ``Thread.start()`` and release it in that
        thread's own ``finally``. Release begins a fresh idle interval.
        """
        name = label or "background"
        with self._lock:
            self._take_busy_locked()
            self._holds[name] = self._holds.get(name, 0) + 1
        try:
            yield
        finally:
            with self._lock:
                self._drop_busy_locked()
                # Two sessions can overlap under one label (the capture slot frees before
                # the hold does), so it survives until its LAST holder leaves.
                remaining = self._holds.get(name, 0) - 1
                if remaining > 0:
                    self._holds[name] = remaining
                else:
                    self._holds.pop(name, None)

    def _idle_status(self) -> tuple[bool, float, int]:
        """``(expired, idle_seconds, active)``, read atomically."""
        with self._lock:
            active = self._active_requests
            idle = time.monotonic() - self._last_request
        return active == 0 and idle >= self._idle_threshold, idle, active

    def _log_deferred_exit(self, log: logging.Logger, idle: float, active: int) -> None:
        """Report an idle exit held open by in-flight work, at most once per
        DEFERRED_EXIT_LOG_PERIOD_SEC, and at WARNING past HOLD_LEAK_WARN_AFTER_SEC of
        unbroken busy time. One rate limiter covers both levels, so an INFO can delay the
        first WARNING by up to one period.

        Called only from the timer thread, so the rate-limit timestamp needs no lock; the
        counters it reads do.
        """
        now = time.monotonic()
        if (
            self._deferred_logged_at is not None
            and now - self._deferred_logged_at < DEFERRED_EXIT_LOG_PERIOD_SEC
        ):
            return
        self._deferred_logged_at = now
        with self._lock:
            holds = ",".join(sorted(self._holds)) or "none"
            busy_for = (
                0.0 if self._busy_since is None else now - self._busy_since
            )
        leaked = busy_for >= HOLD_LEAK_WARN_AFTER_SEC
        log_event(
            log,
            "systemd.idle_exit_deferred",
            active=active,
            idle_s=round(idle),
            busy_for_s=round(busy_for),
            threshold_s=round(self._idle_threshold),
            holds=holds,
            level=logging.WARNING if leaked else logging.INFO,
        )

    def stop(self) -> None:
        """For tests."""
        self._stopped = True

    def _run(self) -> None:
        while not self._stopped:
            time.sleep(self._poll_sec)
            if self._stopped:
                return
            expired, idle, active = self._idle_status()
            # Would have exited, but something is still in flight.
            if active and idle >= self._idle_threshold:
                self._log_deferred_exit(logger, idle, active)
            if expired:
                logger.info(
                    "systemd idle-exit: no requests for %.0fs (threshold %.0fs)",
                    idle, self._idle_threshold,
                )
                notify_stopping()
                # os._exit, not sys.exit: see class docstring.
                os._exit(0)


def no_hold(label: str = "") -> contextlib.AbstractContextManager[None]:
    """The null :meth:`IdleShutdownTracker.hold`, so a call site that spawns background work
    states which it wants. For work that cannot outlive its request, or where there is no
    tracker."""
    del label  # signature parity with hold()
    return contextlib.nullcontext()


def install_request_idle_bump(handler_cls, tracker: IdleShutdownTracker) -> None:
    """Track parsed requests from dispatch start through handler completion.

    ``BaseHTTPRequestHandler`` calls ``parse_request`` only after it has read a request
    line, so an idle keep-alive connection does not count as active. The
    ``handle_one_request`` finally hook covers exceptions and responses that never reach
    ``send_response``.
    """
    original_log_request = handler_cls.log_request
    original_parse_request = handler_cls.parse_request
    original_handle_one_request = handler_cls.handle_one_request
    marker = "_jts_idle_request_active"

    def log_and_bump(self, code="-", size="-"):
        tracker.bump()
        return original_log_request(self, code, size)

    def parse_and_track(self):
        parsed = original_parse_request(self)
        if parsed:
            tracker.request_started()
            setattr(self, marker, True)
        return parsed

    def handle_and_release(self):
        try:
            return original_handle_one_request(self)
        finally:
            if getattr(self, marker, False):
                setattr(self, marker, False)
                tracker.request_finished()

    handler_cls.log_request = log_and_bump
    handler_cls.parse_request = parse_and_track
    handler_cls.handle_one_request = handle_and_release
