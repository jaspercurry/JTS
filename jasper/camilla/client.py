# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import os
import threading
import time
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, Awaitable, Callable, TypeVar

from jasper.platform.atomic_io import flock_held
from jasper.camilla.config_contract import (
    DEFAULT_CAMILLA_PORT,
    VolumeLimitViolation,
    check_volume_limit,
    check_volume_limit_file,
)
from jasper.camilla.emit import DEFAULT_VOLUME_LIMIT_DB
from jasper.platform.env_load import bounded_env_int
from jasper.platform.log_event import log_event
from jasper.camilla.volume_latch import (
    READBACK_TOLERANCE_DB,
    duck_release_target_db,
    fader_matches,
)
from jasper.camilla.volume_owner import volume_owner

if TYPE_CHECKING:
    from camilladsp import CamillaClient

# `camilladsp` is a Pi-side runtime dependency that a dev machine may lack, so
# `CamillaController._ensure` imports it lazily.

logger = logging.getLogger(__name__)

MIN_MAIN_VOLUME_DB = -150.0
MAX_MAIN_VOLUME_DB = DEFAULT_VOLUME_LIMIT_DB

# Seconds. The pinned pycamilladsp passes no timeout to ``create_connection``,
# and websocket-client copies its process-wide default onto each new socket. So
# setting that default around connect bounds the handshake and every later
# command on the connection. The default is global: the lock serializes the
# override across controllers.
CAMILLA_OPERATION_TIMEOUT_S = 2.0
CAMILLA_ATTEMPT_BUDGET_S = 5.0
# Seconds after a failed call during which the transport is presumed still
# wedged, so the zero-delay reconnect retry is skipped. Remove this memory if
# event=camilla.call_abandoned stops appearing in a month of speaker logs.
CAMILLA_FAILURE_MEMORY_S = 1.0
_WEBSOCKET_DEFAULT_TIMEOUT_LOCK = threading.Lock()

# CamillaDSP ramps a main-volume change over `volume_ramp_time`: 400 ms unset,
# as in every JTS config. The hold is slightly longer, so the fade has finished.
MAIN_VOLUME_RAMP_SETTLE_S = 0.45

# How far a graph mutation ducks the main fader before the swap. It covers the
# broadband gain step between two graphs: the outgoing graph's headroom charge,
# at most 22.5 dB measured on a shipped profile. See ADR-0213.
GRAPH_SWAP_DUCK_DB = 25.0

_T = TypeVar("_T")

# What the fader should read now, ignoring any duck. `VolumeCoordinator` owns
# that fact and cannot be constructed here, so a process that has one registers
# it. Per process, not per controller: graph swaps run on short-lived
# `primary_controller()` instances that no coordinator sees.
CanonicalTargetDbProvider = Callable[[], Awaitable[float]]

_canonical_target_db_provider: CanonicalTargetDbProvider | None = None


def set_canonical_target_db_provider(
    provider: CanonicalTargetDbProvider | None,
) -> None:
    global _canonical_target_db_provider
    _canonical_target_db_provider = provider


@dataclass
class _ThreadAttempt:
    """Cancellation bridge for one synchronous pycamilladsp operation."""

    cancelled: threading.Event = field(default_factory=threading.Event)
    started: threading.Event = field(default_factory=threading.Event)


def _coerce_main_volume_db(db: float) -> float:
    """Validate and clamp Camilla's process-wide main fader.

    CamillaDSP accepts positive gain unless the loaded YAML sets
    `devices.volume_limit`, so every Python write passes this clamp too.
    """
    try:
        value = float(db)
    except (TypeError, ValueError) as e:
        raise ValueError(f"main_volume_db must be numeric, got {db!r}") from e
    if not math.isfinite(value):
        raise ValueError(f"main_volume_db must be finite, got {db!r}")
    clamped = max(MIN_MAIN_VOLUME_DB, min(MAX_MAIN_VOLUME_DB, value))
    if clamped != value:
        log_event(
            logger,
            "camilla.main_volume_clamped",
            level=logging.WARNING,
            requested_db=value,
            clamped_db=clamped,
        )
    return clamped


def _level_pair(levels: Sequence[float | None] | None) -> tuple[float, float]:
    """(left, right) in dBFS. A right channel with no value repeats the left one; a
    left channel with no value is ``-inf``."""
    if not levels:
        return float("-inf"), float("-inf")
    left = float(levels[0]) if levels[0] is not None else float("-inf")
    right = (
        float(levels[1])
        if len(levels) > 1 and levels[1] is not None
        else left
    )
    return left, right


def _level_list(levels: Sequence[float | None] | None) -> list[float]:
    """Every channel in dBFS, in order. A channel Camilla reports as ``None`` is
    ``-inf``; no channel data at all is an empty list."""
    if not levels:
        return []
    return [float(v) if v is not None else float("-inf") for v in levels]


class CamillaUnavailable(Exception):
    """CamillaDSP's websocket can't be reached after a reconnect attempt.

    Public methods take ``best_effort=True`` to turn this into a None or False
    result, for callers that must keep working through a CamillaDSP restart.
    """


class CamillaConfigRejected(CamillaUnavailable):
    """CamillaDSP was reachable and answered, but refused the config itself.

    A subclass, so every ``except CamillaUnavailable`` site keeps its control
    flow; the class name in the failure logs tells the two apart.
    """


def _transport_error(exc: BaseException) -> CamillaUnavailable:
    try:
        from camilladsp.exceptions import ConfigValidationError  # lazy: camilladsp is optional on dev machines
    except ImportError:
        return CamillaUnavailable(str(exc))
    if isinstance(exc, ConfigValidationError):
        return CamillaConfigRejected(str(exc))
    return CamillaUnavailable(str(exc))


@contextlib.contextmanager
def _best_effort(op: str, enabled: bool, level: int = logging.DEBUG) -> Iterator[None]:
    """Log an unreachable CamillaDSP instead of raising, when ``enabled``; the
    caller then falls through to its own None or False."""
    try:
        yield
    except CamillaUnavailable as e:
        if not enabled:
            raise
        logger.log(level, "camilla unavailable; %s skipped: %s", op, e)


class CamillaController:
    """Async wrapper around the synchronous pycamilladsp client: each call runs in
    a worker thread, bounded in time, with one reconnect retry."""

    def __init__(self, host: str, port: int) -> None:
        from jasper.camilla.apply import CANONICAL_DSP_WRITER_LOCK_PATH

        self._host = host
        self._port = port
        self._client: CamillaClient | None = None
        self._lock = asyncio.Lock()
        self._failed_at: float | None = None
        self._abandon_logged = False
        # Tests replace this attribute; there is no env or config override.
        self._graph_mutation_lock_path = CANONICAL_DSP_WRITER_LOCK_PATH

    def _ensure(
        self,
        cancelled: threading.Event | None = None,
    ) -> CamillaClient:
        if self._client is None:
            from camilladsp import CamillaClient  # lazy, see module top.
            import websocket

            client = CamillaClient(self._host, self._port)
            # Publish before connect: a cancellation must reach the websocket
            # while connect's GetVersion recv is in flight.
            self._client = client
            try:
                with _WEBSOCKET_DEFAULT_TIMEOUT_LOCK:
                    if cancelled is not None and cancelled.is_set():
                        raise asyncio.CancelledError
                    previous_timeout = websocket.getdefaulttimeout()
                    websocket.setdefaulttimeout(CAMILLA_OPERATION_TIMEOUT_S)
                    try:
                        client.connect()
                    finally:
                        websocket.setdefaulttimeout(previous_timeout)
            except BaseException:  # noqa: BLE001
                if self._client is client:
                    self._client = None
                raise
        return self._client

    def _invoke(
        self,
        fn: Callable[[CamillaClient], _T],
        attempt: _ThreadAttempt,
    ) -> _T:
        """Run one operation in a worker thread, the cold websocket handshake
        included: that handshake must never block the event loop."""
        attempt.started.set()
        if attempt.cancelled.is_set():
            raise asyncio.CancelledError
        client = self._ensure(attempt.cancelled)
        if attempt.cancelled.is_set():
            raise asyncio.CancelledError
        return fn(client)

    def _abort_active_websocket(self) -> None:
        """Wake a worker blocked in send/recv.

        ``disconnect()`` takes pycamilladsp's own query lock, so calling it while
        another thread is blocked in ``recv`` can deadlock. websocket-client's
        ``abort`` wakes a recv in another thread and does not take that lock.
        """
        client = self._client
        websocket = getattr(client, "_ws", None)
        abort = getattr(websocket, "abort", None)
        if abort is not None:
            try:
                abort()
            except Exception:  # noqa: BLE001
                # The worker may have replaced _ws since the lookup. Its socket
                # timeout is the backstop.
                pass

    async def _run_attempt(
        self,
        fn: Callable[[CamillaClient], _T],
    ) -> _T:
        attempt = _ThreadAttempt()
        worker = asyncio.create_task(asyncio.to_thread(self._invoke, fn, attempt))
        loop = asyncio.get_running_loop()
        budget: asyncio.Future[None] = loop.create_future()

        def expire_budget() -> None:
            if not budget.done():
                budget.set_result(None)

        budget_handle = loop.call_later(
            CAMILLA_ATTEMPT_BUDGET_S,
            expire_budget,
        )

        async def drain_worker() -> None:
            """Drain despite repeated cancellation of this coroutine."""
            while not worker.done():
                try:
                    await asyncio.shield(worker)
                except asyncio.CancelledError:
                    if not worker.done():
                        self._abort_active_websocket()
                except BaseException:  # noqa: BLE001
                    break
            if worker.done() and not worker.cancelled():
                # Retrieve the exception, or asyncio reports it as never
                # retrieved.
                try:
                    worker.result()
                except BaseException:  # noqa: BLE001
                    pass

        def stop_worker() -> None:
            attempt.cancelled.set()
            if attempt.started.is_set():
                self._abort_active_websocket()
            else:
                # Still queued in the executor, so it owns no thread yet.
                worker.cancel()

        try:
            waiting: set[asyncio.Future[Any]] = {worker, budget}
            done, _pending = await asyncio.wait(
                waiting, return_when=asyncio.FIRST_COMPLETED,
            )
            if worker in done:
                return worker.result()

            # The socket timeout bounds one recv; this budget bounds a composite
            # operation (cold connect plus several commands).
            task = asyncio.current_task()
            cancellations_before_drain = task.cancelling() if task else 0
            stop_worker()
            await drain_worker()
            self._client = None
            if task and task.cancelling() > cancellations_before_drain:
                raise asyncio.CancelledError
            log_event(
                logger,
                "camilla.operation_timeout",
                level=logging.DEBUG,
                host=self._host,
                port=self._port,
                budget_s=CAMILLA_ATTEMPT_BUDGET_S,
            )
            raise TimeoutError(
                f"CamillaDSP operation exceeded {CAMILLA_ATTEMPT_BUDGET_S:.1f}s"
            )
        except asyncio.CancelledError as cancelled:
            stop_worker()
            log_event(
                logger,
                "camilla.operation_cancelled",
                level=logging.DEBUG,
                host=self._host,
                port=self._port,
            )

            # Cancellation does not stop a running thread. Keep the controller
            # lock until the worker has exited, or a later caller could overlap
            # a mutation with the abandoned one.
            await drain_worker()
            self._client = None
            raise cancelled
        finally:
            budget_handle.cancel()
            budget.cancel()

    async def close(self) -> None:
        """Disconnect the cached client, so that a short-lived controller frees its
        file descriptor."""
        async with self._lock:
            if self._client is None:
                return
            try:
                await self._run_attempt(lambda client: client.disconnect())
            except Exception as exc:  # noqa: BLE001
                log_event(
                    logger,
                    "camilla.disconnect_failed",
                    level=logging.DEBUG,
                    host=self._host,
                    port=self._port,
                    error=type(exc).__name__,
                )
            finally:
                self._client = None

    async def _call(self, fn: Callable[[CamillaClient], _T]) -> _T:
        async with self._lock:
            started = time.monotonic()
            try:
                result = await self._run_attempt(fn)
            except Exception as e:  # noqa: BLE001
                self._client = None
                error = _transport_error(e)
                # Age from before the attempt: a timeout takes longer to surface
                # than this window lasts.
                armed_at = None if isinstance(error, CamillaConfigRejected) else self._failed_at
                age_s = math.inf if armed_at is None else started - armed_at
                if age_s < CAMILLA_FAILURE_MEMORY_S:
                    self._failed_at = time.monotonic()
                    if not self._abandon_logged:
                        self._abandon_logged = True
                        log_event(
                            logger,
                            "camilla.call_abandoned",
                            level=logging.WARNING,
                            host=self._host,
                            port=self._port,
                            failure_age_s=round(age_s, 3),
                            operation=getattr(fn, "__qualname__", "?"),
                        )
                    raise error from e
                # Retry once: a first failure is usually a CamillaDSP restart.
                # DEBUG, because callers poll at ~4 Hz while CamillaDSP is down.
                log_event(
                    logger,
                    "camilla.operation_retry",
                    level=logging.DEBUG,
                    host=self._host,
                    port=self._port,
                    error=type(e).__name__,
                )
                try:
                    result = await self._run_attempt(fn)
                except Exception as e2:  # noqa: BLE001
                    self._client = None
                    error = _transport_error(e2)
                    rejected = isinstance(error, CamillaConfigRejected)
                    if rejected:
                        self._failed_at, self._abandon_logged = None, False
                    else:
                        self._failed_at = time.monotonic()
                    raise error from e2
            self._failed_at, self._abandon_logged = None, False
            return result

    async def get_volume_db(
        self, *, best_effort: bool = False,
    ) -> float | None:
        with _best_effort("get_volume_db", best_effort):
            return float(await self._call(lambda c: c.volume.main_volume()))
        return None

    async def get_volume_and_mute(
        self, *, best_effort: bool = False,
    ) -> tuple[float, bool] | None:
        """main_volume and main_mute, read together: at 0% the dB value alone does
        not say that the speaker is silent."""
        def read(c):
            return float(c.volume.main_volume()), bool(c.volume.main_mute())
        with _best_effort("get_volume_and_mute", best_effort):
            return await self._call(read)
        return None

    async def get_playback_rms(
        self, *, best_effort: bool = False,
    ) -> tuple[float, float] | None:
        """(left, right) RMS of CamillaDSP's playback signal in dBFS, after every
        attenuation stage. CamillaDSP reports digital silence as -1000.0; ``-inf``
        means that it sent no level."""
        def read(c):
            return _level_pair(c.levels.playback_rms())
        with _best_effort("get_playback_rms", best_effort):
            return await self._call(read)
        return None

    async def get_playback_rms_all(
        self, *, best_effort: bool = False,
    ) -> list[float] | None:
        """Playback RMS in dBFS of every channel, in order: each driver of an
        active crossover."""
        def read(c):
            return _level_list(c.levels.playback_rms())
        with _best_effort("get_playback_rms_all", best_effort):
            return await self._call(read)
        return None

    async def get_playback_peak_all(
        self, *, best_effort: bool = False,
    ) -> list[float] | None:
        """Playback peak in dBFS of every channel, in order, for the last processed
        chunk."""
        def read(c):
            return _level_list(c.levels.playback_peak())
        with _best_effort("get_playback_peak_all", best_effort):
            return await self._call(read)
        return None

    async def get_clipped_samples(
        self, *, best_effort: bool = False,
    ) -> int | None:
        """Clipped samples since the current config was loaded."""
        with _best_effort("get_clipped_samples", best_effort):
            return int(await self._call(lambda c: c.status.clipped_samples()))
        return None

    async def get_runtime_status(
        self, *, best_effort: bool = False,
    ) -> dict[str, Any] | None:
        """A health snapshot. A field whose command this CamillaDSP version does not
        have is omitted."""

        def read(c):
            out: dict[str, Any] = {}
            try:
                out["clipped_samples"] = int(c.status.clipped_samples())
            except OSError:
                # Transport loss must escape, so that _call reconnects.
                raise
            except Exception:  # noqa: BLE001
                pass
            for key, command, coerce in (
                ("buffer_level", "GetBufferLevel", int),
                ("rate_adjust", "GetRateAdjust", float),
                ("capture_rate", "GetCaptureRate", int),
            ):
                try:
                    value = c.query(command)
                except OSError:
                    raise
                except Exception:  # noqa: BLE001
                    continue
                try:
                    out[key] = coerce(value)
                except (TypeError, ValueError):
                    continue
            return out

        with _best_effort("get_runtime_status", best_effort):
            return await self._call(read)
        return None

    async def set_volume_db(
        self, db: float, *, best_effort: bool = False,
    ) -> bool:
        try:
            target = _coerce_main_volume_db(db)
        except ValueError as e:
            if best_effort:
                logger.warning("camilla main_volume rejected: %s", e)
                return False
            raise
        try:
            await self._call(lambda c: c.volume.set_main_volume(target))
            return True
        except CamillaUnavailable as e:
            if best_effort:
                logger.warning(
                    "camilla unavailable; set_volume_db(%.1f) skipped: %s",
                    target, e,
                )
                return False
            raise

    async def set_main_mute(
        self, muted: bool, *, best_effort: bool = False,
    ) -> bool:
        """Set CamillaDSP's process-wide main mute flag, which makes 0% volume a true
        mute without moving the 1-100% curve."""
        target = bool(muted)
        with _best_effort(f"set_main_mute({target})", best_effort, logging.WARNING):
            await self._call(lambda c: c.volume.set_main_mute(target))
            return True
        return False

    async def get_config_file_path(
        self, *, best_effort: bool = False,
    ) -> str | None:
        with _best_effort("get_config_file_path", best_effort):
            return str(await self._call(lambda c: c.config.file_path()))
        return None

    def graph_mutation_in_progress(self) -> bool | None:
        """Is a DSP writer holding the graph-mutation lock right now?

        Observes the flock every writer already takes
        (:func:`jasper.camilla.apply.camilla_graph_mutation`); ``None`` means
        "cannot say". See ADR-0213.

        The probe must stay read-only and create nothing: jasper-voice runs under
        ``ProtectSystem=strict`` with ``/var/lib/camilladsp`` outside its
        ``ReadWritePaths``, where the writers' own ``O_RDWR|O_CREAT`` open would
        raise. A missing lock file means that no writer has ever taken it.
        """
        return flock_held(self._graph_mutation_lock_path, missing=False)

    @contextlib.asynccontextmanager
    async def _graph_mutation(self, source: str, *, duck: bool = True):
        """Admit one CamillaDSP graph mutation, ducked across the swap.

        A swap can move the graph's own gain by tens of dB at an unchanged
        volume, most when a boosted correction and its headroom attenuation go
        away. CamillaDSP ramps a volume change and keeps the fader across a
        reload, so ducking by :data:`GRAPH_SWAP_DUCK_DB` turns that step into a
        fade down and up. The held writer lock is what keeps the 1 Hz volume
        reconciler off the fader meanwhile (ADR-0213).

        The duck rides ``main_volume``, not ``main_mute``: the release algebra
        (ADR-0004) is stated in dB. ``duck=False`` keeps the lock and drops the
        fader bracket, for a write with no gain step to hide.
        """
        from jasper.camilla.apply import camilla_graph_mutation

        async with camilla_graph_mutation(
            source=source,
            lock_path=self._graph_mutation_lock_path,
        ):
            if not duck:
                yield
                return
            before_db = await self.get_volume_db()
            if (
                before_db is None
                or before_db - GRAPH_SWAP_DUCK_DB <= MIN_MAIN_VOLUME_DB
            ):
                # Only a test double gives None: a strict read raises. Otherwise
                # the fader is so low that the duck would clamp, and nothing
                # audible can step.
                yield
                return
            await self.set_volume_db(before_db - GRAPH_SWAP_DUCK_DB)
            try:
                await asyncio.sleep(MAIN_VOLUME_RAMP_SETTLE_S)
                yield
            finally:
                # Shielded: an interrupted release leaves the speaker ducked,
                # and the reconciler may not repair a drop this deep (ADR-0213).
                await asyncio.shield(self._release_graph_swap_duck(before_db))

    async def _release_graph_swap_duck(self, before_db: float) -> None:
        """Release the swap duck, best-effort. Where it lands: ADR-0004."""
        current_db = await self.get_volume_db(best_effort=True)
        reference_db = before_db
        provider = _canonical_target_db_provider
        if provider is not None:
            try:
                reference_db = await provider()
            except (
                CamillaUnavailable, OSError, RuntimeError, TimeoutError, ValueError,
            ):
                logger.warning(
                    "canonical volume target unavailable; releasing duck "
                    "against the entry snapshot instead",
                    exc_info=True,
                )
        target_db = duck_release_target_db(
            reference_db=reference_db,
            current_db=current_db,
            depth_db=GRAPH_SWAP_DUCK_DB,
            entry_db=before_db,
        )
        # Best-effort: a release failure must not mask the mutation's own error.
        if not await self.set_volume_db(target_db, best_effort=True):
            log_event(
                logger,
                "camilla.graph_swap_duck_restore_failed",
                target_db=f"{target_db:.1f}",
                level=logging.WARNING,
            )

    def _refuse_graph(
        self,
        violation: VolumeLimitViolation,
        *,
        source: str,
        best_effort: bool,
    ) -> bool:
        """Never install this graph; ``False`` for a best-effort caller.

        Not a :class:`CamillaUnavailable`: a graph that breaks the ceiling is a
        programming error, which those ``except`` sites must not swallow.
        """
        log_event(
            logger,
            "camilla.graph_refused",
            level=logging.ERROR,
            source=source,
            code=violation.code,
        )
        if best_effort:
            return False
        raise violation

    def _admit_graph(self, text: str, *, source: str, best_effort: bool) -> bool:
        """Whether this graph text may reach CamillaDSP (ADR-0313)."""
        try:
            check_volume_limit(text)
        except VolumeLimitViolation as e:
            return self._refuse_graph(e, source=source, best_effort=best_effort)
        return True

    def _graph_replaced(self) -> None:
        if (self._host, self._port) == _primary_endpoint():
            from jasper.camilla.audition_claim import graph_replaced  # lazy: import cost (keeps active_speaker out of every camilla importer)

            graph_replaced()

    async def set_config_file_path(
        self, path: str, *, best_effort: bool = False, duck: bool = True,
    ) -> bool:
        """Set the persisted YAML path before asking CamillaDSP to reload.

        ``duck=False`` requires the same live-edit proof as
        :meth:`set_active_config_raw`, including when the filename changes.
        """
        source = "camilla.set_config_file_path"
        try:
            check_volume_limit_file(path)
        except VolumeLimitViolation as e:
            if isinstance(e.__cause__, (OSError, UnicodeDecodeError)):
                log_event(
                    logger,
                    "camilla.graph_admission_unreadable",
                    level=logging.WARNING,
                    source=source,
                    path=path,
                    err=type(e.__cause__).__name__,
                )
            return self._refuse_graph(e, source=source, best_effort=best_effort)

        def write_and_reload(c):
            c.config.set_file_path(path)
            c.general.reload()
            return True

        with _best_effort(f"set_config_file_path({path})", best_effort, logging.WARNING):
            async with self._graph_mutation(source, duck=duck):
                loaded = bool(await self._call(write_and_reload))
                if loaded:
                    self._graph_replaced()
                return loaded
        return False

    async def set_active_config_raw(
        self, config: str, *, best_effort: bool = False,
        duck: bool = True,
    ) -> bool:
        """Apply a complete YAML config and leave the persisted config path alone.

        ``duck=False`` skips the fader bracket and keeps the writer lock. Two
        callers may ask for it: a graph that CamillaDSP updates in place, proved
        by :func:`jasper.active_speaker.tune.apply.live_edit.plan_live_edit` against the running one
        (a moved trim lands as a level step, ADR-0219); and the measurement
        session graph, installed once into a session that already holds the fader
        with voice paused. Every other caller ducks.
        """
        if not isinstance(config, str) or not config.strip():
            if best_effort:
                logger.warning("camilla active config rejected: empty config")
                return False
            raise ValueError("config must be a non-empty YAML string")

        source = "camilla.set_active_config_raw"
        if not self._admit_graph(config, source=source, best_effort=best_effort):
            return False

        with _best_effort("set_active_config_raw", best_effort, logging.WARNING):
            async with self._graph_mutation(source, duck=duck):
                await self._call(lambda c: c.config.set_active_raw(config))
                self._graph_replaced()
                return True
        return False

    async def get_active_config_raw(
        self, *, best_effort: bool = False,
    ) -> str | None:
        """The RUNNING graph, as CamillaDSP re-serializes it: a normalized,
        default-filled superset of the text that was written.

        :meth:`set_active_config_raw` leaves the persisted path unchanged, so
        :meth:`get_config_file_path` cannot verify a live audition; this can.
        """
        with _best_effort("get_active_config_raw", best_effort):
            raw = await self._call(lambda c: c.config.active_raw())
            return str(raw) if raw is not None else None
        return None

    async def normalize_config_raw(
        self, config: str, *, best_effort: bool = False,
    ) -> str | None:
        """``config`` as CamillaDSP itself canonicalizes it, without applying it: the
        text to compare with :meth:`get_active_config_raw`.

        **Must NOT take ``camilla_graph_mutation``**, unlike its neighbours. It
        mutates nothing, and ``classify_active_bass_extension_graph`` calls it
        under that lock from an ``asyncio.gather`` child. The lock is re-entrant
        per task and that child is a new task, so it would wait the full
        ``DEFAULT_DSP_WRITER_LOCK_TIMEOUT_S`` and then fail a healthy proof.
        """
        import yaml

        if not isinstance(config, str) or not config.strip():
            raise ValueError("config must be a non-empty YAML string")
        with _best_effort("normalize_config_raw", best_effort):
            parsed = await self._call(lambda c: c.config.parse_yaml(config))
            return parsed if isinstance(parsed, str) else yaml.safe_dump(parsed)
        return None

    async def patch_config(
        self, patch: dict[str, Any], *, best_effort: bool = False,
    ) -> bool:
        """Write parameters of filters that are already running.

        CamillaDSP 4.1 has ``PatchConfig``; the pinned pycamilladsp does not wrap
        it, so this goes through ``query``.

        Serialized with every other DSP writer, but NOT ducked. Nothing in
        ``PatchConfig`` makes that safe: a patch that rewrote a filter chain would
        step like any swap. So every caller must bound what it patches (a clamped
        trim, one limiter value) and never patch anything structural.
        """
        if not isinstance(patch, dict) or not patch:
            if best_effort:
                logger.warning("camilla config patch rejected: empty patch")
                return False
            raise ValueError("patch must be a non-empty mapping")

        source = "camilla.patch_config"
        if "devices" in patch:
            # `devices` is where the hearing ceiling lives (ADR-0313).
            return self._refuse_graph(
                VolumeLimitViolation(
                    "config patch must not write devices",
                    code="patch_touches_devices",
                ),
                source=source,
                best_effort=best_effort,
            )

        with _best_effort("patch_config", best_effort, logging.WARNING):
            async with self._graph_mutation(source, duck=False):
                await self._call(lambda c: c.query("PatchConfig", arg=patch))
                return True
        return False


def _primary_endpoint() -> tuple[str, int]:
    return (os.environ.get("JASPER_CAMILLA_HOST", "127.0.0.1"),
            bounded_env_int("JASPER_CAMILLA_PORT", DEFAULT_CAMILLA_PORT, lo=1, hi=65535))


def primary_controller() -> CamillaController:
    """The always-on CamillaDSP (camilla#1).

    Does not build :class:`jasper.voice.config.Config`, whose provider validation
    must not block DSP recovery and setup.
    """
    return CamillaController(*_primary_endpoint())


def crossover_controller() -> CamillaController:
    """The endpoint-crossover CamillaDSP (camilla#2) of an active leader. The
    multiroom reconciler enables and disables its unit; while the unit is enabled,
    it also starts at boot."""
    host = os.environ.get("JASPER_CAMILLA2_HOST", "127.0.0.1")
    port = int(os.environ.get("JASPER_CAMILLA2_PORT", "1235"))
    return CamillaController(host, port)


class CamillaVolumeError(RuntimeError):
    """A main-fader read or write could not be completed and verified."""


async def _with_primary_controller(
    work: Callable[[CamillaController], Awaitable[float | None]],
) -> float | None:
    """Run one fader operation on a short-lived primary controller. Its own time
    bounds and one retry apply, so a synchronous caller needs no watchdog."""
    controller = primary_controller()
    try:
        return await work(controller)
    except CamillaUnavailable as exc:
        raise CamillaVolumeError(f"CamillaDSP is unreachable: {exc}") from exc
    finally:
        await controller.close()


def read_main_volume_db() -> float:
    """Read the main fader, for a synchronous one-shot CLI.

    Raises :class:`CamillaVolumeError` instead of returning a sentinel: a caller
    that brackets an audible measurement needs the exact number or a refusal.
    """

    async def read(controller: CamillaController) -> float | None:
        return await controller.get_volume_db()

    volume = asyncio.run(_with_primary_controller(read))
    if volume is None or not math.isfinite(volume):
        raise CamillaVolumeError(f"Camilla main_volume is not finite: {volume!r}")
    return float(volume)


def declare_main_volume_db(db: float) -> None:
    """Declare the main fader's level through its one owner, then confirm it by
    readback.

    The write still passes :func:`_coerce_main_volume_db`'s ceiling clamp: a
    request above the ceiling lands AT the ceiling, and the readback then refuses.

    A declaration, not a claim: the callers are one-shot operator CLIs whose duck
    and restore straddle two ``asyncio.run`` calls, and a claim held between them
    would outlive the loop it was taken on.

    Refuses when no owner is registered in this process
    (``install_env_canonical_target_provider``).
    """
    if not math.isfinite(db):
        raise CamillaVolumeError(f"refusing non-finite Camilla volume: {db!r}")

    owner = volume_owner()
    if owner is None:
        raise CamillaVolumeError(
            "the speaker volume owner is not registered in this process"
        )

    async def read_back(controller: CamillaController) -> float | None:
        return await controller.get_volume_db()

    async def write() -> float | None:
        await owner.declare_household_level_db(db)
        return await _with_primary_controller(read_back)

    actual = asyncio.run(write())
    if actual is None or not math.isfinite(actual):
        raise CamillaVolumeError(
            f"Camilla volume readback is not finite after setting {db:.2f} dB"
        )
    if not fader_matches(actual, db, tolerance_db=READBACK_TOLERANCE_DB):
        raise CamillaVolumeError(
            f"Camilla volume readback mismatch: wrote {db:.2f} dB, read {actual:.2f} dB"
        )
