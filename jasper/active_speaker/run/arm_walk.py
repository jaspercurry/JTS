# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Drive the crossover position gate with the lab turntable arm.

One turn per held capture: poll status -> power preflight -> move -> settle -> position-ready. The walk ends when its
session publishes a terminal ``capture.status`` (:data:`SESSION_ENDED_STATUSES`).

Safety:

* Power is read before every WALK move, and any sign voids the attestation, because the saved zero may no longer be the
  acoustic axis. The park is not re-checked here: the adapter's own preflight still blocks a brownout move.
* A pose outside :data:`~jasper.active_speaker.run.stops.ARM_ENVELOPE_DEG` is refused before any move.
* The arm parks at 0 deg and is verified on EVERY exit path, including :data:`PARK_ON_SIGNALS`.
* The settle never goes under :data:`SETTLE_FLOOR_S`: checked at configure time and MEASURED per release.

The operator answers ONCE with ``--attest-rig-clear``, and every move carries the adapter's two ``--confirm-*`` flags.
"""

from __future__ import annotations

import json
import logging
import shlex
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Protocol, Sequence

from jasper.active_speaker.plan.movers import MOVER_ARM
from jasper.active_speaker.refusals import (
    REASON_ARM_HOST_STUCK, REASON_ARM_PARK_UNCONFIRMED, REASON_INTERNAL_ERROR, REASON_USER_STOPPED,
)
from jasper.active_speaker.run.capture_status import SESSION_ENDED_STATUSES
from jasper.active_speaker.run.poll_backoff import next_poll_s
from jasper.active_speaker.run.position_gate import POSITION_READY_ENDPOINT as POSITION_READY_PATH
from jasper.active_speaker.run.stops import ARM_ENVELOPE_DEG
from jasper.active_speaker.run.wizard_client import CAPTURE_CANCEL_PATH, STATUS_PATH, WizardClient
from jasper.platform.log_event import log_event

logger = logging.getLogger(__name__)


#: The owner's stated minimum settle. A configured settle under this is refused; a MEASURED one ends the walk, because
#: the capture is not the pose it says.
SETTLE_FLOOR_S = 10.0

#: The settle proven on hardware; it spends 5% of the gate's 600 s hold.
DEFAULT_SETTLE_S = 30.0

#: Settle after the park move, before reading the offset back.
PARK_SETTLE_S = 10.0

#: How close to zero a parked arm must read. The adapter reports hundredths.
PARK_TOLERANCE_DEG = 0.05

DEFAULT_IDLE_CEILING_S = 1200.0

DEFAULT_STUCK_ALARM_S = 300.0

#: How long the status may stay unreadable. A blip is absorbed; a wrong ``--hostname``, a 403 or a stopped wizard never
#: clears.
DEFAULT_UNREADABLE_CEILING_S = 60.0

DEFAULT_TOOL_PATH = Path(__file__).resolve().parents[1] / "turntable" / "jts_turntable.py"

# #2516: the vendor adapter retries offset, probe and position itself. A second stop is safe because it is idempotent
# before the absolute position re-homes.
_VENDOR_HEARTBEAT_FRAME_ERROR = "heartbeat byte appeared inside a protocol frame"
_VENDOR_RETRY_S = 1.0

#: Every adapter verb this module may emit. ``set-zero`` is absent: no automated walk may redefine the saved
#: acoustic-axis zero.
_TOOL_SUBCOMMANDS = frozenset({"detect", "power", "stop", "position", "offset"})


EXIT_OK = 0
#: A power sign voided the attestation. The arm is parked; fix the supply.
EXIT_POWER_VOID = 3
EXIT_MOVE_FAILED = 4
EXIT_STUCK = 6
EXIT_SESSION_FAILED = 7
EXIT_IDLE_CEILING = 8
EXIT_SETTLE_FLOOR = 11
#: Refused as configured, before anything moved.
EXIT_REFUSED = 12
#: The session did not accept a position-ready: nothing was released, so the walk stops rather than count a capture that
#: never began.
EXIT_RELEASE_REJECTED = 13
#: Unreadable for a whole :data:`DEFAULT_UNREADABLE_CEILING_S`, usually a wrong ``--hostname``.
EXIT_STATUS_UNREACHABLE = 14
#: The session was STOPPED: not :data:`EXIT_OK` (fewer positions than planned), not :data:`EXIT_SESSION_FAILED` (no
#: error to report).
EXIT_SESSION_STOPPED = 15

#: Signals that stop a walk THROUGH its park. SIGHUP is how a REMOTE walk is stopped: sshd hangs up the process group
#: when the transport goes away.
PARK_ON_SIGNALS: tuple[signal.Signals, ...] = (
    signal.SIGHUP, signal.SIGINT, signal.SIGTERM,
)
SIGNAL_EXIT_BASE = 128
#: Ended by a signal, with the park RUN on the way out.
EXIT_HANGUP_PARKED = SIGNAL_EXIT_BASE + int(signal.SIGHUP)
EXIT_INTERRUPTED_PARKED = SIGNAL_EXIT_BASE + int(signal.SIGINT)
EXIT_TERMINATED_PARKED = SIGNAL_EXIT_BASE + int(signal.SIGTERM)

EXIT_NAMES: Mapping[int, str] = {
    EXIT_OK: "ok",
    EXIT_POWER_VOID: "power_void",
    EXIT_MOVE_FAILED: "move_failed",
    EXIT_STUCK: "stuck",
    EXIT_SESSION_FAILED: "session_failed",
    EXIT_IDLE_CEILING: "idle_ceiling",
    EXIT_SETTLE_FLOOR: "settle_floor",
    EXIT_REFUSED: "refused",
    EXIT_RELEASE_REJECTED: "release_rejected",
    EXIT_STATUS_UNREACHABLE: "status_unreachable",
    EXIT_SESSION_STOPPED: "session_stopped",
    EXIT_HANGUP_PARKED: "hangup_parked",
    EXIT_INTERRUPTED_PARKED: "interrupted_parked",
    EXIT_TERMINATED_PARKED: "terminated_parked",
}


def install_park_on_signals() -> None:
    """The FIRST SIGHUP/SIGTERM/SIGINT becomes ``SystemExit``; the rest are ignored.

    :meth:`ArmWalk.run` parks in a ``finally``, which Python's default for SIGHUP and SIGTERM skips. The unwind IS the
    park, and the park drives the adapter as a subprocess: a second ``SystemExit`` during it would abandon the arm at an
    unknown angle. The adapter's own subprocess timeout bounds the park; ``SIGKILL`` is the escape hatch.
    """
    def _stop_once(signum: int, _frame: object) -> None:
        for sig in PARK_ON_SIGNALS:
            signal.signal(sig, signal.SIG_IGN)
        # The shell's own spelling for "ended by this signal".
        sys.exit(SIGNAL_EXIT_BASE + signum)

    for sig in PARK_ON_SIGNALS:
        signal.signal(sig, _stop_once)


class ArmWalkRefused(Exception):
    """The run may not start as configured. Nothing has moved."""


@dataclass(frozen=True)
class PowerVerdict:
    """One power reading; only a ``clean`` one admits a motion."""

    clean: bool
    detail: str


@dataclass(frozen=True)
class Pending:
    """``capture.position_pending``, typed."""

    index: int
    attempt: int
    degrees: int
    role: str = ""

    @property
    def key(self) -> tuple[int, int]:
        return (self.index, self.attempt)


@dataclass(frozen=True)
class Poll:
    """One read of the envelope.

    ``readable`` is apart from ``in_flight``: an unreadable poll still reports ``in_flight=True``, so a URL typo is
    not diagnosed as a stuck capture; :data:`WalkConfig.unreadable_ceiling_s` ends an unbroken run of them. ``ended``
    is the TERMINAL ``capture.status`` of a finished session, or empty: with no capture block at all, no session has
    opened yet. ``failed_error`` is the session's OWN error string.
    """

    pending: Pending | None
    in_flight: bool
    failed_error: str | None = None
    readable: bool = True
    ended: str = ""
    mover: str | None = None
    progress: tuple[Mapping[str, Any], str] | None = None
    session_id: str = ""
    capture: Mapping[str, Any] | None = None


class Mover(Protocol):
    """The positioner. Every method is a real hardware round trip."""

    def power(self) -> PowerVerdict: ...

    def move_to(self, degrees: int) -> bool:
        """Move to a signed absolute angle. ``True`` only on a confirmed ok."""

    def offset_deg(self) -> float | None:
        """The signed readback from the saved zero, ``None`` if unreadable. Its sign is negated upstream, so callers
        read the MAGNITUDE only.
        """


class Session(Protocol):
    def poll(self) -> Poll: ...

    def release(self, index: int, attempt: int) -> tuple[int, str]:
        """POST position-ready. Returns ``(http_status, body)``."""

    def cancel(self, reason: str = REASON_USER_STOPPED) -> tuple[int, str]:
        """POST capture-cancel. Returns ``(http_status, body)``; never raises."""


def parse_power(payload: Mapping[str, Any]) -> PowerVerdict:
    """The adapter's ``power`` JSON as a verdict, failing closed. Stricter than the adapter's own motion gate, which
    reads CURRENT flags for an attended human: nobody watches this walk, and after a sag since boot the saved zero may
    not have survived.
    """
    status = payload.get("power", {}).get("status", {})
    if not isinstance(status, Mapping) or not status.get("available"):
        detail = "power status unavailable"
        if isinstance(status, Mapping) and status.get("detail"):
            detail = str(status["detail"])
        return PowerVerdict(False, detail)
    current = tuple(str(f) for f in status.get("current_flags") or ())
    history = tuple(str(f) for f in status.get("history_flags") or ())
    if current or history:
        return PowerVerdict(
            False,
            "power flags: current=[{}] since_boot=[{}]".format(
                ",".join(current) or "-", ",".join(history) or "-"
            ),
        )
    return PowerVerdict(True, str(status.get("raw") or "throttled=0x0"))


def _port_holder(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Who held the port, from a ``port_busy`` refusal's ``holder`` (#5381).

    The adapter records its own parsed argv; none of its options takes a secret.
    """
    holder = payload.get("holder")
    if not isinstance(holder, Mapping):
        return {}
    argv = holder.get("argv")
    return {
        "holder_pid": holder.get("pid"),
        "holder_argv": shlex.join(map(str, argv)) if isinstance(argv, list) else str(argv),
    }


@dataclass
class TurntableMover:
    """The ``jts_turntable.py`` adapter as a subprocess, never imported, so each command gets a clean serial session and
    the adapter's one-retry recovery.
    """

    tool_path: Path = DEFAULT_TOOL_PATH
    timeout_s: float = 300.0
    python: str = field(default_factory=lambda: sys.executable)
    run: Callable[..., Any] = subprocess.run
    sleep: Callable[[float], None] = time.sleep
    move_failure: Mapping[str, Any] = field(init=False, default_factory=dict)
    _stderr_tail: str = field(init=False, default="")
    _after_retry: bool = field(init=False, default=False)

    def _invoke(self, subcommand: str, *rest: str) -> tuple[int, Mapping[str, Any]]:
        if subcommand not in _TOOL_SUBCOMMANDS:
            raise AssertionError(f"not an allowed adapter verb: {subcommand!r}")
        argv = [self.python, str(self.tool_path), "--json", subcommand, *rest]
        for attempt in (1, 2):
            self._after_retry = attempt == 2
            try:
                proc = self.run(
                    argv, capture_output=True, text=True, timeout=self.timeout_s
                )
            except (OSError, subprocess.SubprocessError) as exc:
                self._stderr_tail = ""
                return 1, {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
            try:
                payload = json.loads(str(getattr(proc, "stdout", "") or ""))
            except ValueError:
                payload = {"ok": False, "error": "adapter did not answer JSON"}
            if not isinstance(payload, Mapping):
                payload = {"ok": False, "error": "adapter did not answer an object"}
            stderr = str(getattr(proc, "stderr", "") or "").rstrip()
            self._stderr_tail = stderr.splitlines()[-1][-200:] if stderr else ""
            code = int(getattr(proc, "returncode", 1))
            error = f"{stderr}\n{payload.get('error', '')}"
            # The adapter refuses port_busy before it opens the port, so a refused stop or position sent zero bytes and
            # is safe to retry once.
            if (
                attempt == 1
                and code
                and (
                    (subcommand == "stop" and _VENDOR_HEARTBEAT_FRAME_ERROR in error)
                    or (subcommand in {"stop", "position"}
                        and payload.get("code") == "port_busy")
                )
            ):
                log_event(
                    logger,
                    "arm_walk.vendor_tool_retried",
                    subcommand=subcommand,
                    attempt=2,
                    **_port_holder(payload),
                )
                self.sleep(_VENDOR_RETRY_S)
                continue
            return code, payload
        raise AssertionError("vendor retry loop exhausted")

    def available(self) -> bool:
        _, payload = self._invoke("detect")
        return bool(payload.get("ok"))

    def power(self) -> PowerVerdict:
        _, payload = self._invoke("power")
        return parse_power(payload)

    def move_to(self, degrees: int) -> bool:
        # The vendor stop request is the movement handshake, not a brake.
        self.move_failure = {}
        code, payload = self._invoke("stop")
        if code or not payload.get("ok"):
            self._record_move_failure("stop", code, payload)
            return False
        code, payload = self._invoke(
            "position",
            str(int(degrees)),
            "--confirm-rig-clear",
            "--confirm-zero-valid",
        )
        if code or not payload.get("ok"):
            self._record_move_failure("position", code, payload)
            return False
        return True

    def _record_move_failure(
        self, subcommand: str, code: int, payload: Mapping[str, Any]
    ) -> None:
        self.move_failure = {
            "subcommand": subcommand,
            "exit_code": code,
            "code": payload.get("code", ""),
            "stderr_tail": self._stderr_tail or str(payload.get("error", ""))[-200:],
            "after_retry": self._after_retry or bool(payload.get("retried")),
            **_port_holder(payload),
        }
        log_event(
            logger,
            "arm_walk.vendor_tool_failed",
            level=logging.ERROR,
            **self.move_failure,
        )

    def offset_deg(self) -> float | None:
        _, payload = self._invoke("offset")
        result = payload.get("result")
        if not payload.get("ok") or not isinstance(result, Mapping):
            return None
        try:
            return float(result["offset_degrees"])
        except (KeyError, TypeError, ValueError):
            return None


#: How long one discovery of the adapter answers a page that asks again every
#: 1.5 s: each discovery is a Python subprocess (ADR-0226).
ARM_DISCOVERY_REUSE_S = 30.0
#: Discovery lists the serial devices and never opens the link (``jts_turntable.py detect``).
ARM_DISCOVERY_TIMEOUT_S = 5.0
_arm_discovered: list[tuple[float, bool]] = []


def mover_present(mover: str | None, *, reuse_s: float = 0.0) -> bool:
    """Whether a plan's mover is here: the arm by the adapter's own discovery, reused for ``reuse_s``; a person always
    is."""
    if mover != MOVER_ARM:
        return True
    now = time.monotonic()
    if _arm_discovered and now - _arm_discovered[0][0] < reuse_s:
        return _arm_discovered[0][1]
    present = TurntableMover(timeout_s=ARM_DISCOVERY_TIMEOUT_S).available()
    _arm_discovered[:] = [(now, present)]
    return present


#: The wizard's refusal of a stale cancel (HTTP 400): a park that raced the session's natural end, or a second tab's
#: Stop.
_CAPTURE_ALREADY_GONE_MARKER = "already stopped"


def _capture_already_gone(status: int, body: str) -> bool:
    if status == 200:
        return False
    try:
        error = json.loads(body).get("error", "")
    except (TypeError, ValueError, AttributeError):
        error = body
    return _CAPTURE_ALREADY_GONE_MARKER in str(error).lower()


class LoopbackSession(WizardClient):
    def poll(self) -> Poll:
        status, body = self.open(STATUS_PATH)
        if status != 200:
            logger.warning("status read returned %s", status)
            return poll_from_status(None)
        try:
            payload = json.loads(body)
        except ValueError:
            logger.warning("status was not JSON")
            return poll_from_status(None)
        return poll_from_status(payload if isinstance(payload, Mapping) else None)

    def release(self, index: int, attempt: int) -> tuple[int, str]:
        return self.post(POSITION_READY_PATH, {"index": int(index), "attempt": int(attempt)})

    def cancel(self, reason: str = REASON_USER_STOPPED) -> tuple[int, str]:
        return self.post(CAPTURE_CANCEL_PATH, {"reason": reason})


class Trail:
    """The walk's ``event=arm_walk.*`` lines, each carrying the joined session id."""

    def __init__(self) -> None:
        self.session_id = ""

    def join(self, session_id: str) -> None:
        if session_id and not self.session_id:
            self.session_id = session_id
            self.emit("joined")

    def emit(self, action: str, *, level: int = logging.INFO, **fields: Any) -> None:
        log_event(logger, f"arm_walk.{action}", level=level, **fields, session_id=self.session_id)


@dataclass(frozen=True)
class WalkConfig:
    """The arm's movement and polling clocks."""

    settle_s: float = DEFAULT_SETTLE_S
    poll_s: float = 3.0
    idle_ceiling_s: float = DEFAULT_IDLE_CEILING_S
    stuck_alarm_s: float = DEFAULT_STUCK_ALARM_S
    unreadable_ceiling_s: float = DEFAULT_UNREADABLE_CEILING_S

    def __post_init__(self) -> None:
        if self.settle_s < SETTLE_FLOOR_S:
            raise ArmWalkRefused(
                f"settle {self.settle_s:.1f}s is under the {SETTLE_FLOOR_S:.0f}s "
                "floor a landed arm needs"
            )
        if self.poll_s <= 0:
            raise ArmWalkRefused("poll interval must be above zero")


class RunOwnedArm:
    def __init__(self, mover: TurntableMover, session: LoopbackSession, config: WalkConfig) -> None:
        self._stop, self._finished = threading.Event(), threading.Event()
        self._walk = ArmWalk(mover, session, config, should_stop=self._stop.is_set)
        self._code, self._error = EXIT_REFUSED, ""
        self._answer: dict[str, Any] | None = None
        # Covers a poll and a serve in flight, the retries of all three moves, the park's own retry, HTTP and CSRF, and
        # both settles.
        self.timeout_s = (8 * mover.timeout_s + 7 * _VENDOR_RETRY_S + 6 * session._timeout
                          + config.settle_s + PARK_SETTLE_S
                          + next_poll_s(float("inf"), changed=False, initial_s=config.poll_s))
        self._thread = threading.Thread(target=self._run, name="round-arm", daemon=False)

    def __enter__(self) -> RunOwnedArm:
        self._thread.start()
        return self

    def _run(self) -> None:
        try:
            self._code = self._walk.run()
        except SystemExit as exc:
            self._code = exc.code if isinstance(exc.code, int) and exc.code in EXIT_NAMES else EXIT_REFUSED
        except BaseException as exc:  # noqa: BLE001 -- worker faults belong in the answer
            self._error = type(exc).__name__
        finally:
            self._finished.set()

    def finish(self) -> dict[str, Any]:
        if self._answer is None:
            self._stop.set()
            # CPython 3.12 can mark an interrupted join stopped before the worker exits.
            finished = self._finished.wait(self.timeout_s)
            if finished:
                self._thread.join()
            self._answer = {"arm": {
                "exit": EXIT_NAMES[self._code] if finished else REASON_ARM_PARK_UNCONFIRMED,
                "summary": f"{self._error}: {self._walk.summary()}" if self._error else self._walk.summary(),
                **({"error_type": self._error} if self._error else {}),
            }}
        return self._answer

    def __exit__(self, exc_type: Any, exc: Any, traceback: Any) -> None:
        try:
            self.finish()
        except BaseException:  # noqa: BLE001 -- cleanup must preserve an in-flight exception
            if exc is None:
                raise


class ArmWalk:
    """One foreground walk that parks whatever happens."""

    def __init__(
        self,
        mover: Mover,
        session: Session,
        config: WalkConfig,
        *,
        trail: Trail | None = None,
        should_stop: Callable[[], bool] = lambda: False,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._should_stop = should_stop
        self._mover = mover
        self._session = session
        self._config = config
        self._trail = trail or Trail()
        self._clock = clock
        self._sleep = sleep
        self._parked = False
        self._saw_session = False
        self._capture_ended = False
        self._served: set[tuple[int, int]] = set()
        self._releases: list[tuple[int, int, float]] = []


    def run(self) -> int:
        """Walk, then park. The park sits in a ``finally``, so it covers a clean return, any exception and a park
        signal's ``SystemExit``.
        """
        reason = REASON_INTERNAL_ERROR
        verdict_reached = False
        try:
            code = self._walk()
            reason = {EXIT_OK: EXIT_NAMES[EXIT_IDLE_CEILING], EXIT_STUCK: REASON_ARM_HOST_STUCK}.get(code, EXIT_NAMES[code])
            verdict_reached = True
        except KeyboardInterrupt:
            reason = REASON_USER_STOPPED
            raise
        except SystemExit as signal_exit:
            reason = (REASON_USER_STOPPED if signal_exit.code == EXIT_INTERRUPTED_PARKED else
                      EXIT_NAMES.get(signal_exit.code, REASON_INTERNAL_ERROR) if isinstance(signal_exit.code, int) else REASON_INTERNAL_ERROR)
            raise
        finally:
            if not verdict_reached:
                exc = sys.exc_info()[1]
                self._trail.emit(
                    "aborted",
                    level=logging.ERROR,
                    error=f"{type(exc).__name__}: {exc}" if exc else "no verdict",
                )
            self._park(reason)
        return code


    def _poll(self) -> Poll:
        """One read of the envelope, and the ``_saw_session`` latch. An UNREADABLE poll never sets it, so a 403 is not
        diagnosed as a stuck capture.
        """
        poll = self._session.poll()
        if poll.in_flight and poll.readable:
            self._saw_session = True
            self._trail.join(poll.session_id)
        return poll

    def _walk(self) -> int:
        cfg = self._config
        first = self._poll()
        self._trail.emit(
            "up",
            rig_clear_attested=True,
            settle_s=cfg.settle_s,
            settle_floor_s=SETTLE_FLOOR_S,
            envelope_deg=ARM_ENVELOPE_DEG,
            idle_ceiling_s=cfg.idle_ceiling_s,
            stuck_alarm_s=cfg.stuck_alarm_s,
            unreadable_ceiling_s=cfg.unreadable_ceiling_s,
        )
        verdict = self._mover.power()
        if not verdict.clean:
            self._trail.emit("power_void", level=logging.ERROR,
                             when="start", detail=verdict.detail)
            return EXIT_POWER_VOID
        self._trail.emit("start_offset", offset_deg=self._mover.offset_deg())

        now = self._clock()
        idle_since = last_progress = now
        progress = first.progress
        unreadable_since: float | None = None if first.readable else now
        first_poll = True
        interval_s = cfg.poll_s
        while True:
            poll = self._poll()
            if poll.ended and self._saw_session:
                return self._session_ended(poll)
            if self._should_stop():
                raise SystemExit(EXIT_TERMINATED_PARKED)
            changed = first_poll or (poll.readable and poll.progress != progress)

            if poll.readable:
                if poll.in_flight and changed:
                    idle_since = last_progress = self._clock()
                progress = poll.progress
                changed = changed or unreadable_since is not None
                unreadable_since = None
            else:
                if unreadable_since is None:
                    unreadable_since = self._clock()
                unreadable_for = self._clock() - unreadable_since
                if unreadable_for > self._config.unreadable_ceiling_s:
                    self._trail.emit(
                        "status_unreachable",
                        level=logging.ERROR,
                        unreadable_s=round(unreadable_for, 1),
                        released=len(self._served),
                        detail=(
                            "the status endpoint has not answered once -- check "
                            "--hostname and --base-url before suspecting the "
                            "session"
                        ),
                    )
                    return EXIT_STATUS_UNREACHABLE

            if poll.mover is not None and poll.mover != MOVER_ARM:
                self._trail.emit("mover_mismatch", level=logging.ERROR, mover=poll.mover)
                return EXIT_REFUSED

            if poll.pending is not None:
                if poll.pending.key not in self._served:
                    code = self._serve(poll.pending)
                    if code is not None:
                        return code
                    idle_since = last_progress = self._clock()
                    changed = True
            if (
                poll.readable
                and poll.in_flight
                and self._clock() - last_progress > self._config.stuck_alarm_s
            ):
                self._trail.emit(
                    "stuck",
                    level=logging.ERROR,
                    quiet_s=round(self._clock() - last_progress, 1),
                    released=len(self._served),
                    detail="the executor status and take counters stopped changing",
                )
                return EXIT_STUCK

            if self._clock() - idle_since > self._config.idle_ceiling_s:
                self._trail.emit(
                    "idle_ceiling",
                    level=logging.INFO if self._served else logging.ERROR,
                    idle_s=round(self._clock() - idle_since, 1),
                    released=len(self._served),
                )
                return EXIT_OK if self._served else EXIT_IDLE_CEILING
            interval_s = next_poll_s(interval_s, changed=changed, initial_s=cfg.poll_s)
            first_poll = False
            self._sleep(interval_s)

    def _serve(self, pending: Pending) -> int | None:
        """Move, settle, release; ``None`` when the walk continues."""
        self._trail.emit(
            "pending",
            index=pending.index,
            attempt=pending.attempt,
            degrees=pending.degrees,
            role=pending.role or "-",
        )
        if abs(pending.degrees) > ARM_ENVELOPE_DEG:
            self._trail.emit("move_refused", level=logging.ERROR,
                             degrees=pending.degrees,
                             envelope_deg=ARM_ENVELOPE_DEG, reason="envelope")
            return EXIT_MOVE_FAILED
        verdict = self._mover.power()
        if not verdict.clean:
            self._trail.emit("power_void", level=logging.ERROR,
                             when="before_move", degrees=pending.degrees,
                             detail=verdict.detail)
            return EXIT_POWER_VOID
        if not self._mover.move_to(pending.degrees):
            self._trail.emit("move_failed", level=logging.ERROR,
                             index=pending.index, degrees=pending.degrees,
                             **getattr(self._mover, "move_failure", {}))
            return EXIT_MOVE_FAILED
        moved_at = self._clock()
        self._trail.emit("moved", index=pending.index, degrees=pending.degrees,
                         settle_s=self._config.settle_s)
        self._sleep(self._config.settle_s)
        settled = self._clock() - moved_at
        if settled < SETTLE_FLOOR_S:
            self._trail.emit("settle_floor", level=logging.ERROR,
                             index=pending.index, settled_s=round(settled, 1),
                             floor_s=SETTLE_FLOOR_S)
            return EXIT_SETTLE_FLOOR
        status, body = self._session.release(pending.index, pending.attempt)
        if status != 200:
            self._trail.emit(
                "release_rejected",
                level=logging.ERROR,
                index=pending.index,
                attempt=pending.attempt,
                degrees=pending.degrees,
                http=status,
                body=body[:300],
            )
            return EXIT_RELEASE_REJECTED
        self._trail.emit(
            "released",
            index=pending.index,
            attempt=pending.attempt,
            degrees=pending.degrees,
            settled_s=round(settled, 1),
            http=status,
            body=body[:300],
        )
        self._served.add(pending.key)
        self._releases.append((pending.index, pending.degrees, settled))
        return None

    def _session_ended(self, poll: Poll) -> int:
        """The session's terminal status as this walk's exit code.

        The caller waits for ``_saw_session``: the wizard keeps ONE capture slot with the FINISHED session's block in
        it, and a walk launches BEFORE its session opens, so its first polls read the previous round's terminal block.
        """
        self._capture_ended = True
        if poll.failed_error is not None:
            self._trail.emit("session_failed", level=logging.ERROR,
                             error=poll.failed_error)
            return EXIT_SESSION_FAILED
        stopped = poll.ended == "stopped"
        self._trail.emit(
            "session_ended",
            level=logging.ERROR if stopped else logging.INFO,
            status=poll.ended,
            released=len(self._served),
        )
        return EXIT_SESSION_STOPPED if stopped else EXIT_OK


    def _cancel_capture(self, reason: str) -> None:
        """Best-effort: stop the box's own capture session; never raises.

        Skipped after a terminal status, because no matching capture is left. A cancel that races the session's own end
        gets that same refusal and is reported ok.
        """
        if self._capture_ended:
            return
        try:
            status, body = self._session.cancel(reason)
        except Exception as exc:  # noqa: BLE001 -- the park must still run
            self._trail.emit(
                "capture_cancel", level=logging.WARNING, ok=False,
                reason=reason, error=f"{type(exc).__name__}: {exc}",
            )
            return
        ok = status == 200 or _capture_already_gone(status, body)
        self._trail.emit(
            "capture_cancel", level=logging.INFO if ok else logging.WARNING,
            ok=ok, status=status, reason=reason,
        )

    def _park(self, reason: str = REASON_INTERNAL_ERROR) -> None:
        """Home the arm and verify the MAGNITUDE. Idempotent; never raises.

        Cancels the box's capture first: a park signal would otherwise leave the box playing its program until the
        session's own gate expires (#2912).
        """
        if self._parked:
            return
        self._parked = True
        self._cancel_capture(reason)
        try:
            moved = self._mover.move_to(0)
            if not moved and getattr(self._mover, "move_failure", {}).get("code") == "port_busy":
                self._sleep(_VENDOR_RETRY_S)
                moved = self._mover.move_to(0)
            self._sleep(PARK_SETTLE_S)
            offset = self._mover.offset_deg()
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
            # Raising here, in the walk's own `finally`, would replace the walk's verdict with the park's.
            self._trail.emit("parked", level=logging.ERROR, ok=False,
                             error=f"{type(exc).__name__}: {exc}")
            return
        if offset is None:
            self._trail.emit("parked", level=logging.ERROR, ok=False,
                             moved=moved, offset_deg="unreadable",
                             detail="park could not be verified -- check the rig",
                             **({} if moved else getattr(self._mover, "move_failure", {})))
            return
        at_zero = abs(offset) < PARK_TOLERANCE_DEG
        self._trail.emit(
            "parked",
            level=logging.INFO if at_zero and moved else logging.ERROR,
            ok=bool(at_zero and moved),
            moved=moved,
            offset_deg=round(offset, 3),
            tolerance_deg=PARK_TOLERANCE_DEG,
            releases=len(self._releases),
            **({} if moved else getattr(self._mover, "move_failure", {})),
        )


    def summary(self) -> str:
        if not self._releases:
            return "no positions were released"
        return f"{len(self._releases)} releases: " + ", ".join(
            f"#{index}@{deg:+d}deg/{settled:.0f}s"
            for index, deg, settled in self._releases
        )


def pending_from_capture(capture: Mapping[str, Any]) -> Pending | None:
    """``capture.position_pending`` as a :class:`Pending`. ``None`` when it is absent, malformed or held for a PERSON: a
    hold this loop cannot parse, or was not asked for, is one it must not move for.
    """
    raw = capture.get("join") or capture.get("position_pending")
    if not isinstance(raw, Mapping) or "index" not in raw or "degrees" not in raw:
        return None
    if raw.get("mover") != MOVER_ARM:
        return None
    try:
        return Pending(
            index=int(raw["index"]),
            attempt=int(raw.get("attempt", 1)),
            degrees=int(raw["degrees"]),
            role=str(raw.get("role") or ""),
        )
    except (TypeError, ValueError):
        return None


def poll_from_status(status: Mapping[str, Any] | None) -> Poll:
    """``GET /sound/speaker/crossover/status`` as one :class:`Poll`; ``None`` is an UNREADABLE envelope.

    A capture block is not by itself a live session: the wizard keeps the FINISHED session's block in its one slot.
    """
    if status is None:
        return Poll(None, True, None, readable=False)
    capture = status.get("capture")
    if not isinstance(capture, Mapping):
        return Poll(None, False, None)
    state = str(capture.get("status") or "")
    failed = None
    if state == "failed":
        failed = str(capture.get("error") or "(the session supplied no error)")
    ended = state if state in SESSION_ENDED_STATUSES else ""
    held = capture.get("join") or capture.get("position_pending")
    run = capture.get("run")
    run = run if isinstance(run, Mapping) else {}
    return Poll(
        pending_from_capture(capture), not ended, failed, ended=ended,
        mover=str(held.get("mover") or "") if isinstance(held, Mapping) else None,
        progress=(run, state),
        session_id=str(capture.get("session_id") or ""),
        capture=capture,
    )


__all__: Sequence[str] = (
    "ARM_ENVELOPE_DEG",
    "POSITION_READY_PATH",
    "ArmWalk",
    "ArmWalkRefused",
    "LoopbackSession",
    "DEFAULT_IDLE_CEILING_S",
    "DEFAULT_SETTLE_S",
    "DEFAULT_STUCK_ALARM_S",
    "DEFAULT_TOOL_PATH",
    "EXIT_HANGUP_PARKED",
    "EXIT_IDLE_CEILING",
    "EXIT_INTERRUPTED_PARKED",
    "EXIT_MOVE_FAILED",
    "EXIT_NAMES",
    "EXIT_OK",
    "EXIT_POWER_VOID",
    "EXIT_REFUSED",
    "EXIT_SESSION_FAILED",
    "EXIT_SESSION_STOPPED",
    "EXIT_SETTLE_FLOOR",
    "EXIT_STUCK",
    "EXIT_TERMINATED_PARKED",
    "PARK_ON_SIGNALS",
    "PARK_SETTLE_S",
    "PARK_TOLERANCE_DEG",
    "SESSION_ENDED_STATUSES",
    "SETTLE_FLOOR_S",
    "SIGNAL_EXIT_BASE",
    "Mover",
    "Pending",
    "Poll",
    "PowerVerdict",
    "Session",
    "Trail",
    "TurntableMover",
    "WalkConfig",
    "mover_present",
    "parse_power",
    "pending_from_capture",
    "poll_from_status",
)
