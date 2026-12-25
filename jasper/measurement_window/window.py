# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Measurement-window coordinator.

`measurement_window()` pauses everything that would interfere with a clean room
measurement, then restores on exit: mux's diagnostic gate (every music lane),
voice_daemon's WakeLoop plus the TTS owner's content meter (fan-in, or outputd on
a bonded passive speaker) via MEASURE_PAUSE, and jasper-control's volume level
writes. CamillaDSP is NOT paused: the sweep must take the same DSP path music
takes. Each enforcement point keeps a self-expiring lease of its own.
"""
from __future__ import annotations

import asyncio
import logging
import threading
import time
from collections.abc import Callable, Mapping
from contextlib import asynccontextmanager, suppress
from typing import Any, AsyncIterator

from jasper.measurement_window.hold import MEASUREMENT_HOLD_TTL_SEC
from jasper.platform import wire
from jasper.platform.control_client import AsyncControlClient
from jasper.platform.status_socket import VOICE_CONTROL_SOCKET_PATH
from jasper.platform.uds import daemon_command
from jasper.platform.uds import mux_socket_command as _mux_socket_command
from jasper.platform.log_event import log_event

logger = logging.getLogger("jasper.measurement_window")


# Cadence of the voice pause's and the volume hold's renewals: one window can span
# a whole run (ADR-0305). This plus VOICE_MEASURE_PAUSE_TIMEOUT_SEC must stay under
# the daemon's voice_lease.MEASUREMENT_AUTOCLEAR_SEC.
MEASUREMENT_LEASE_REFRESH_SEC = 60.0
# Back-off before re-trying a failed mux-gate or volume-hold renewal; a failed
# voice renewal aborts the window instead.
MEASUREMENT_LEASE_RETRY_SEC = 5.0
# Deadline for the daemon's MEASURE_PAUSE reply — a contract, not a local
# timeout: the daemon may hold it while draining in-flight assistant audio, so
# voice_lease.MEASUREMENT_INFLIGHT_DRAIN_SEC must stay under it.
VOICE_MEASURE_PAUSE_TIMEOUT_SEC = 3.0
MEASUREMENT_FANIN_LABEL = "correction"
MEASUREMENT_GATE_OWNER = "correction-measurement"
MEASUREMENT_GATE_REFRESH_SEC = 20.0
# Inter-attempt sleep for _release_measurement_gate, on the way OUT; the refresh
# loop backs off on MEASUREMENT_LEASE_RETRY_SEC.
MEASUREMENT_GATE_RETRY_SEC = 0.1
# Deadline for one jasper-mux control round trip, so a wedged UDS cannot outlive it
# while mux's lease ages. NOT the voice daemon's VOICE_MEASURE_PAUSE_TIMEOUT_SEC,
# which merely shares its value.
MEASUREMENT_GATE_COMMAND_TIMEOUT_SEC = 3.0
# Abort the owning window before mux's availability lease
# (mux.FANIN_TEST_LEASE_SEC) can expire and reopen music into a live sweep. mux
# stamps its expiry before replying, so what has to clear that lease counts
# MEASUREMENT_GATE_COMMAND_TIMEOUT_SEC twice.
MEASUREMENT_GATE_ABORT_SEC = 40.0
# jasper-control's volume hold: it refuses volume level writes over HTTP while a
# measurement holds the fader.
MEASUREMENT_HOLD_PATH = "/measurement/hold"
MEASUREMENT_HOLD_RELEASE_PATH = "/measurement/release"
# One jasper-control round trip. Loopback HTTP, so this is a wedged-daemon bound,
# not a latency budget.
MEASUREMENT_HOLD_COMMAND_TIMEOUT_SEC = 3.0
# The isolation mode declared to jasper-control, one of hold.MEASUREMENT_HOLD_MODES.
MEASUREMENT_HOLD_MODE = "gate"

# One window at a time per PROCESS: a plain check-and-set before the first await.
# NOT an asyncio.Lock, which binds to one loop and would break the per-test
# asyncio.run() loops. Cross-process exclusion is jasper-control's measurement hold.
_window_active = False


class MeasurementWindowError(RuntimeError):
    """A precondition failed or isolation could not be proven/restored."""

    def __init__(self, message: str, *, reason: str) -> None:
        super().__init__(message)
        self.reason = reason


def _measurement_gate_held(
    payload: object,
    *,
    gate_owner: str = MEASUREMENT_GATE_OWNER,
) -> bool:
    if not isinstance(payload, Mapping):
        return False
    return (
        payload.get("test_source") == MEASUREMENT_FANIN_LABEL
        and payload.get("active_source") == MEASUREMENT_FANIN_LABEL
        and payload.get("test_owner") == gate_owner
    )


async def _acquire_measurement_gate(
    *,
    gate_owner: str = MEASUREMENT_GATE_OWNER,
) -> None:
    """Ask mux to exclude every music lane and verify the landed state."""

    try:
        payload = await _mux_socket_command(
            wire.mux_test_select(MEASUREMENT_FANIN_LABEL, gate_owner),
            timeout=MEASUREMENT_GATE_COMMAND_TIMEOUT_SEC,
        )
    except (
        OSError,
        RuntimeError,
        ValueError,
        TypeError,
        UnicodeError,
        asyncio.TimeoutError,
    ) as exc:
        raise MeasurementWindowError(
            f"Could not isolate the measurement lane: {exc}",
            reason="gate_acquire_failed",
        ) from exc
    if not _measurement_gate_held(payload, gate_owner=gate_owner):
        raise MeasurementWindowError(
            "Mux did not confirm the isolated measurement lane.",
            reason="gate_not_confirmed",
        )
    log_event(
        logger,
        "correction.measurement_gate",
        action="acquire",
        owner=gate_owner,
        result="ok",
    )


async def _release_measurement_gate(
    *,
    gate_owner: str = MEASUREMENT_GATE_OWNER,
    allow_other_owner: bool = False,
) -> None:
    """Release our mux gate, retrying and requiring owner-aware landed state.

    ``allow_other_owner`` is only for cleanup after an indeterminate acquire: a
    gate another owner holds stays untouched.
    """

    last_error = "mux did not confirm release"
    for attempt in range(3):
        try:
            payload = await _mux_socket_command(
                wire.mux_test_release(gate_owner),
                timeout=MEASUREMENT_GATE_COMMAND_TIMEOUT_SEC,
            )
            if isinstance(payload, Mapping) and (
                payload.get("test_source") is None
                and payload.get("test_owner") is None
            ):
                log_event(
                    logger,
                    "correction.measurement_gate",
                    action="release",
                    owner=gate_owner,
                    result="ok",
                )
                return
            last_error = "mux still reports a selected test lane"
        except (
            OSError,
            RuntimeError,
            ValueError,
            TypeError,
            UnicodeError,
            asyncio.TimeoutError,
        ) as exc:
            last_error = str(exc)
            # A lost RELEASE response may still have landed. STATUS also lets
            # cleanup tell another feature's owner apart without releasing it.
            try:
                status = await _mux_socket_command(
                    wire.STATUS, timeout=MEASUREMENT_GATE_COMMAND_TIMEOUT_SEC,
                )
            except (
                OSError,
                RuntimeError,
                ValueError,
                TypeError,
                UnicodeError,
                asyncio.TimeoutError,
            ):
                status = None
            if isinstance(status, Mapping):
                owner = status.get("test_owner")
                if owner is None and status.get("test_source") is None:
                    return
                if allow_other_owner and owner != gate_owner:
                    return
        if attempt < 2:
            await asyncio.sleep(MEASUREMENT_GATE_RETRY_SEC)
    log_event(
        logger,
        "correction.measurement_gate",
        action="release",
        owner=gate_owner,
        result="failed",
        reason=last_error,
        level=logging.ERROR,
    )
    raise MeasurementWindowError(
        f"Could not release the isolated measurement lane: {last_error}",
        reason="gate_release_failed",
    )


# Tests monkeypatch this attribute.
async def _measurement_hold_command(path: str, body: dict) -> tuple[int, dict]:
    """Transport failures propagate; the callers own the policy."""
    client = AsyncControlClient(timeout=MEASUREMENT_HOLD_COMMAND_TIMEOUT_SEC)
    response = await client.post(path, body)
    try:
        payload = response.json()
    except (ValueError, UnicodeDecodeError):
        payload = None
    return response.status, payload if isinstance(payload, dict) else {}


async def _acquire_measurement_hold(owner: str) -> bool:
    """Take (or renew) jasper-control's volume hold; True when it is ours.

    Fail-soft on unreachable: the writes this lease holds back are served BY
    jasper-control, so a down daemon cannot cause the hazard. Fail-CLOSED on 409:
    a different measurement holds the speaker, the cross-process mutex
    ``_window_active`` cannot be. False means "not yet": the refresh task retries.
    """
    try:
        status, payload = await _measurement_hold_command(
            MEASUREMENT_HOLD_PATH,
            {"owner": owner, "mode": MEASUREMENT_HOLD_MODE},
        )
    except (
        OSError,
        RuntimeError,
        ValueError,
        TypeError,
        UnicodeError,
        asyncio.TimeoutError,
    ) as exc:
        # RuntimeError covers platform.control_client's ControlError.
        logger.warning(
            "jasper-control measurement hold unavailable (%s) — proceeding "
            "without it; host-slider volume observations are not held off",
            exc,
        )
        return False
    if status == 409:
        raise MeasurementWindowError(
            payload.get("error")
            or "a measurement is already in progress on this speaker",
            reason="measurement_in_progress",
        )
    if status < 200 or status >= 300:
        logger.warning(
            "jasper-control refused the measurement hold (HTTP %s: %s) — "
            "proceeding without it; host-slider volume observations are not "
            "held off",
            status,
            payload.get("error", ""),
        )
        return False
    return True


async def _release_measurement_hold(owner: str) -> None:
    """Never raises: the hold self-expires after ``hold.MEASUREMENT_HOLD_TTL_SEC``.

    Unlike the mux gate, whose failed release leaves household music silent and
    therefore must be surfaced.
    """
    try:
        status, payload = await _measurement_hold_command(
            MEASUREMENT_HOLD_RELEASE_PATH, {"owner": owner},
        )
    except (
        OSError,
        RuntimeError,
        ValueError,
        TypeError,
        UnicodeError,
        asyncio.TimeoutError,
    ) as exc:
        logger.error(
            "measurement hold release failed (%s) — jasper-control's %.0fs "
            "TTL will recover it",
            exc,
            MEASUREMENT_HOLD_TTL_SEC,
        )
        return
    if status < 200 or status >= 300:
        logger.error(
            "measurement hold release refused (HTTP %s: %s) — "
            "jasper-control's %.0fs TTL will recover it",
            status,
            payload.get("error", ""),
            MEASUREMENT_HOLD_TTL_SEC,
        )


async def _stop_lease_refresh(
    task: "asyncio.Task[MeasurementWindowError | None] | None", label: str,
) -> MeasurementWindowError | None:
    """Cancel one lease-renewal task; return the error it gave up with, if it
    aborted the window.

    A dead renewal task must never bypass MEASURE_RESUME, the mux-gate release, or
    the volume-hold release, so its failure is logged rather than propagated out of
    ``finally``.
    """
    if task is None:
        return None
    task.cancel()
    try:
        return await task
    except asyncio.CancelledError:
        pass
    except Exception:  # noqa: BLE001 - see the docstring
        logger.exception("%s refresh task failed", label)
    return None


async def _voice_uds_command(
    socket_path: str, cmd: str, *, timeout: float = 5.0,
) -> dict[str, Any]:
    """voice_daemon's control socket WITHOUT platform.uds's connect retry.

    ``VOICE_MEASURE_PAUSE_TIMEOUT_SEC`` is the daemon's drain contract: a connect
    retry that ate into it would fail a window against a daemon that answered
    inside its own budget.
    """
    return await daemon_command(
        socket_path, cmd, timeout=timeout, daemon="voice_daemon",
    )


async def _check_no_active_voice_session(socket_path: str) -> None:
    """Refuse to open a measurement window unless voice STATUS proves idle."""
    try:
        status = await _voice_uds_command(
            socket_path, wire.STATUS, timeout=2.0,
        )
    except (
        FileNotFoundError, OSError, asyncio.TimeoutError,
        RuntimeError, ValueError, TypeError, UnicodeError,
    ) as e:
        raise MeasurementWindowError(
            f"Could not verify voice is idle: {e}",
            reason="voice_status_unavailable",
        ) from e
    if status.get("state") not in {"WAKE", "SESSION"}:
        raise MeasurementWindowError(
            "Voice STATUS did not provide a trustworthy WAKE/SESSION state.",
            reason="voice_status_invalid",
        )
    if status.get("state") == "SESSION":
        raise MeasurementWindowError(
            "Voice session is currently active. End it (or wait for it "
            "to end) before starting a measurement.",
            reason="voice_session_active",
        )


async def _refresh_measurement_hold(gate_owner: str, hold_ours: asyncio.Event) -> None:
    """Renew jasper-control's volume hold until cancelled; ``hold_ours`` is set
    while the hold is this window's.

    Also RETRIES a first acquire that did not land: jasper-control is restarted by
    every deploy and is not socket-activated. A failed renewal does NOT clear
    ``hold_ours`` (a lost response may still have landed); a 409 does, and ends
    renewal, because a different owner holds it."""
    delay = MEASUREMENT_LEASE_REFRESH_SEC if hold_ours.is_set() else MEASUREMENT_LEASE_RETRY_SEC
    while True:
        await asyncio.sleep(delay)
        try:
            landed = await _acquire_measurement_hold(gate_owner)
        except MeasurementWindowError as exc:
            logger.warning(
                "measurement hold lost to another owner (%s); stopping renewal", exc,
            )
            hold_ours.clear()
            return
        if landed:
            hold_ours.set()
        delay = MEASUREMENT_LEASE_REFRESH_SEC if landed else MEASUREMENT_LEASE_RETRY_SEC


def _abort_window(
    owner_task: "asyncio.Task[Any] | None", message: str, *, reason: str,
) -> MeasurementWindowError:
    """Cancel the task that entered the window; the error it must raise."""
    error = MeasurementWindowError(message, reason=reason)
    if owner_task is not None:
        owner_task.cancel()
    return error


async def _refresh_measurement_gate_lease(
    gate_owner: str, owner_task: "asyncio.Task[Any] | None",
) -> MeasurementWindowError | None:
    """Renew mux's gate lease until cancelled; abort the window once no
    renewal has landed for MEASUREMENT_GATE_ABORT_SEC."""
    delay = MEASUREMENT_GATE_REFRESH_SEC
    last_confirmed = time.monotonic()
    while True:
        await asyncio.sleep(delay)
        try:
            await _acquire_measurement_gate(gate_owner=gate_owner)
        except MeasurementWindowError as exc:
            logger.warning("measurement gate lease refresh failed: %s", exc)
            if time.monotonic() - last_confirmed >= MEASUREMENT_GATE_ABORT_SEC:
                return _abort_window(
                    owner_task,
                    "Measurement isolation could not be renewed; "
                    "the sweep was stopped before household music "
                    "could re-enter the mix. Check System status "
                    "and try again.",
                    reason="gate_lease_lost",
                )
            delay = MEASUREMENT_LEASE_RETRY_SEC
        else:
            last_confirmed = time.monotonic()
            delay = MEASUREMENT_GATE_REFRESH_SEC


_VOICE_LEASE_LOST = "Voice isolation could not be renewed; the measurement was stopped."


_VOICE_ERRORS = (
    FileNotFoundError, OSError, asyncio.TimeoutError,
    RuntimeError, ValueError, TypeError, UnicodeError,
)


def _voice_paused(resp: object) -> bool:
    return isinstance(resp, dict) and resp.get("result") == "ok" and resp.get("drained") is True


async def _refresh_voice_lease(
    voice_socket_path: str, owner_task: "asyncio.Task[Any] | None",
) -> MeasurementWindowError | None:
    """Renew MEASURE_PAUSE until cancelled; abort the window on a failed renewal."""
    while True:
        await asyncio.sleep(MEASUREMENT_LEASE_REFRESH_SEC)
        try:
            renewal = await _voice_uds_command(
                voice_socket_path, wire.VOICE_MEASURE_PAUSE, timeout=VOICE_MEASURE_PAUSE_TIMEOUT_SEC,
            )
        except _VOICE_ERRORS as exc:
            logger.warning("measurement lease refresh failed: %s", exc)
            return _abort_window(owner_task, _VOICE_LEASE_LOST, reason="voice_lease_lost")
        if not _voice_paused(renewal):
            logger.warning("measurement lease refresh returned non-ok: %s", renewal)
            return _abort_window(owner_task, _VOICE_LEASE_LOST, reason="voice_lease_lost")


async def _pause_voice(
    voice_socket_path: str, owner_task: "asyncio.Task[Any] | None",
) -> "asyncio.Task[MeasurementWindowError | None]":
    """MEASURE_PAUSE the voice daemon and start renewing it; raise unless the
    daemon armed the pause and drained prior assistant audio."""
    try:
        resp = await _voice_uds_command(
            voice_socket_path, wire.VOICE_MEASURE_PAUSE, timeout=VOICE_MEASURE_PAUSE_TIMEOUT_SEC,
        )
    except _VOICE_ERRORS as e:
        raise MeasurementWindowError(
            f"Could not pause voice for measurement: {e}",
            reason="voice_pause_failed",
        ) from e
    if not _voice_paused(resp):
        raise MeasurementWindowError(
            f"Voice daemon did not arm a drained MEASURE_PAUSE: {resp.get('result', 'missing result')}.",
            reason="voice_pause_failed",
        )
    return asyncio.create_task(_refresh_voice_lease(voice_socket_path, owner_task))


async def _resume_voice(voice_socket_path: str) -> None:
    try:
        # A plain read deadline, NOT VOICE_MEASURE_PAUSE_TIMEOUT_SEC: RESUME has
        # no in-playout drain to wait out, and giving up here is recoverable.
        await _voice_uds_command(voice_socket_path, wire.VOICE_MEASURE_RESUME, timeout=3.0)
    except _VOICE_ERRORS as e:
        logger.error(
            "voice_daemon MEASURE_RESUME failed: %s — the "
            "daemon's auto-clear safety timer will recover",
            e,
        )


@asynccontextmanager
async def measurement_window(
    *,
    voice_socket_path: str = VOICE_CONTROL_SOCKET_PATH,
    skip_voice_pause: bool = False,
    skip_music_isolation: bool = False,
    gate_owner: str = MEASUREMENT_GATE_OWNER,
) -> AsyncIterator[None]:
    """Isolate fan-in's correction lane and pause voice, yield, restore.

    Voice fails closed: the window opens only when voice STATUS is trustworthy
    and MEASURE_PAUSE armed a drained pause. ``skip_voice_pause`` is for a caller
    whose jasper-voice is not running (parked, or stopped by the caller);
    ``skip_music_isolation`` is for tests. An isolation loss cancels the task that
    entered the window. ``gate_owner`` is the ONE name of this measurement across
    mux, jasper-control and /state. Raises MeasurementWindowError when a
    precondition fails or isolation cannot be proven or restored.
    """
    # Check-and-set BEFORE the first await, so it is atomic on one loop.
    global _window_active
    if _window_active:
        raise MeasurementWindowError(
            "a measurement is already in progress; wait for the current "
            "sweep to finish or reset before starting another",
            reason="measurement_in_progress",
        )
    _window_active = True

    measurement_gate_cleanup_required = False
    measurement_gate_acquired = False
    measurement_gate_refresh_task: asyncio.Task[MeasurementWindowError | None] | None = None
    hold_ours = asyncio.Event()
    hold_refresh_task: asyncio.Task[None] | None = None
    voice_pause_cleanup_required = False
    lease_refresh_task: asyncio.Task[MeasurementWindowError | None] | None = None
    measurement_owner_task = asyncio.current_task()

    try:
        # Inside the try, so the window flag is cleared even when this raises.
        if not skip_voice_pause:
            await _check_no_active_voice_session(voice_socket_path)

        # Taken BEFORE the mux gate and the voice pause, so a conflicting second
        # measurement is refused before this window disturbs anything.
        if await _acquire_measurement_hold(gate_owner):
            hold_ours.set()
        hold_refresh_task = asyncio.create_task(
            _refresh_measurement_hold(gate_owner, hold_ours)
        )

        if not skip_music_isolation:
            # Cleanup responsibility is established BEFORE the command, so a lost
            # response still releases this exact owner's gate and never another's.
            measurement_gate_cleanup_required = True
            await _acquire_measurement_gate(gate_owner=gate_owner)
            measurement_gate_acquired = True
            measurement_gate_refresh_task = asyncio.create_task(
                _refresh_measurement_gate_lease(gate_owner, measurement_owner_task)
            )

        if not skip_voice_pause:
            # Before PAUSE: a lost response may still have armed the voice gate.
            voice_pause_cleanup_required = True
            lease_refresh_task = await _pause_voice(voice_socket_path, measurement_owner_task)

        logger.info(
            "measurement window OPEN (voice_paused=%s, volume_hold=%s)",
            lease_refresh_task is not None, hold_ours.is_set(),
        )
        yield
    finally:
        # The mutex clears in an INNER finally: after the restore I/O, or a queued
        # second window would run during restoration, and even if that I/O raises,
        # or the mutex would stay taken forever.
        try:
            measurement_gate_lease_error = await _stop_lease_refresh(
                measurement_gate_refresh_task, "measurement gate",
            )
            await _stop_lease_refresh(hold_refresh_task, "measurement hold")
            voice_lease_error = await _stop_lease_refresh(
                lease_refresh_task, "measurement lease",
            )
            if voice_pause_cleanup_required:
                await _resume_voice(voice_socket_path)
            gate_release_error: MeasurementWindowError | None = None
            if measurement_gate_cleanup_required:
                try:
                    await _release_measurement_gate(
                        gate_owner=gate_owner,
                        allow_other_owner=not measurement_gate_acquired,
                    )
                except MeasurementWindowError as exc:
                    # If release truly did not land, the still-held mux gate
                    # keeps music silent; surface the action required.
                    gate_release_error = exc
            # Hold last, so no second measurement can take the speaker while this
            # one still restores.
            if hold_ours.is_set():
                await _release_measurement_hold(gate_owner)
            logger.info("measurement window CLOSED")
            if measurement_gate_lease_error is not None:
                raise measurement_gate_lease_error
            if voice_lease_error is not None:
                raise voice_lease_error
            if gate_release_error is not None:
                raise gate_release_error
        finally:
            _window_active = False


class HeldWindow:
    """A ``measurement_window`` held open for a caller that is not on its loop.

    ``hold`` parks until ``release``; ``holding`` runs the caller's own body inside
    the window. A release arriving before the loop exists is honoured rather than
    lost. Which phase ``error`` belongs to is read off ``held`` and ``lost``.
    """

    def __init__(self, **window_kwargs: Any) -> None:
        self._window_kwargs = window_kwargs
        #: Unblocks a waiting caller: the window is up, or holding it failed.
        self.entered = threading.Event()
        self.held = False
        #: The window ended before anyone released it — its isolation is gone
        #: and whatever the caller is doing has to stop.
        self.lost = threading.Event()
        self.error: BaseException | None = None
        self._releasing = threading.Event()
        self._release: asyncio.Event | None = None
        self._loop: asyncio.AbstractEventLoop | None = None

    def release(self) -> None:
        """Thread-safe, and safe before ``hold`` runs."""

        # Ordered before the wake-up: `holding` re-checks this flag once it owns the
        # asyncio.Event, so an early release is honoured there.
        self._releasing.set()
        if self._loop is None or self._release is None:
            return
        try:
            self._loop.call_soon_threadsafe(self._release.set)
        except RuntimeError:
            pass  # the loop is already gone: the hold ended on its own

    @asynccontextmanager
    async def holding(
        self, *, on_failure: Callable[[BaseException], None] = lambda _e: None,
    ) -> AsyncIterator[asyncio.Event]:
        """Enter the window, yield the Event ``release`` sets. ON its loop.

        A failure is recorded, handed to ``on_failure``, then re-raised.
        """

        try:
            self._loop = asyncio.get_running_loop()
            self._release = asyncio.Event()
            if self._releasing.is_set():
                self._release.set()
            async with measurement_window(**self._window_kwargs):
                self.held = True
                yield self._release
        except BaseException as exc:  # noqa: BLE001
            self.error = exc
            if self.held and not self._releasing.is_set():
                self.lost.set()
            on_failure(exc)
            raise
        finally:
            self.entered.set()

    async def hold(self) -> None:
        """Park until released. Run this ON its loop."""

        # BaseException, not Exception: measurement_window aborts a lost window by
        # CANCELLING the task that entered it, this one. `holding` has recorded it.
        with suppress(BaseException):
            async with self.holding() as release:
                self.entered.set()
                await release.wait()
