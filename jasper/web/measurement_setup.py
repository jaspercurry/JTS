# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Measurement daemon behind the /sound/ measurement pages: the walk that measures the
speaker, and the browser of saved measurements.

This file owns the routes, what each answers, and the recovery at start. The run itself is
:mod:`jasper.active_speaker.run.host`; :mod:`.measurement_slot` holds the one that is live.
No route takes a recording: the microphone is on the speaker's USB port.

A separate service from jasper-web because a run imports numpy/scipy; keeping it apart
keeps the idle management UI cheap on a 1 GB Pi.
"""
from __future__ import annotations

import logging
from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager
from http import HTTPStatus
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

from jasper.active_speaker import state_paths
from jasper.active_speaker.capture import session_volume
from jasper.active_speaker.refusals import (
    ARM_STOP_REASONS, CrossoverV2Refused, REASON_GRAPH_RESTORE_FAILED, REASON_USER_STOPPED,
)
from jasper.active_speaker.run import state as run_state
from jasper.active_speaker.run.capture_source import refusal_envelope
from jasper.audio_measurement.evidence_reasons import EvidenceUnavailable
from jasper.camilla import apply as dsp_apply
from jasper.camilla.client import CamillaUnavailable, primary_controller
from jasper.measurement_window.hold import read_measurement_hold
from jasper.measurement_window.window import MEASUREMENT_GATE_OWNER
from jasper.platform import systemd
from jasper.platform.http_json import JsonAnswer, JsonBodyError
from jasper.platform.log_event import log_event
from jasper.platform.logging_setup import configure_logging
from jasper.volume.volume_process import install_env_canonical_target_provider

from . import _wizard_cli, measurement_volume
from ._common import (
    RouteFn, RouteTable, WizardHandler, begin_request, dispatch_post, json_body, route_path, send_html_response,
)
from .background_loop import run_async
from .measurement_slot import SLOT

logger = logging.getLogger(__name__)

#: Set while a needed startup temporary-graph restore has not succeeded.
_graph_restore_failed = False


class BadRequest(ValueError):
    """The request body is malformed: 400, also where a refusal is a 409."""


class _Handler(WizardHandler):
    # nginx's default client_max_body_size (1 MB) stays above this, so the app,
    # not a raw 413, refuses an oversized body.
    max_json_bytes = 64 * 1024
    #: Bound per server by :func:`_make_handler_class`.
    idle_hold: Callable[[str], AbstractContextManager[Any]]

    def _read_json(self) -> dict[str, Any]:
        """A malformed body answers with its sentence and no code: this page reads a code as a
        row of the refusal registry."""
        try:
            return super()._read_json()
        except JsonBodyError as exc:
            raise BadRequest("invalid Content-Length" if exc.code == "invalid_content_length" else str(exc)) from exc

    @contextmanager
    def _hang_up_logged(self) -> Iterator[None]:
        """A poller that hung up (a closed tab) has nobody left to answer."""
        try:
            yield
        except (BrokenPipeError, ConnectionResetError) as exc:
            log_event(logger, "correction.client_disconnected",
                      path=route_path(self.path), error=type(exc).__name__)

    def do_GET(self) -> None:
        with self._hang_up_logged():
            super().do_GET()

    def do_POST(self) -> None:
        with self._hang_up_logged():
            dispatch_post(self, self.post_routes, guard=self.post_guard, run=type(self).post_run)


# The bodies are module-level functions, not methods: a body bound to the class
# would be dispatched past any override on the per-server subclass
# `_make_handler_class` builds.

def _get_crossover(handler: _Handler) -> None:
    from . import measurement_page  # lazy: import cost

    send_html_response(handler, measurement_page.render_page(begin_request(handler)["csrf_token"]))


def _get_measurements(handler: _Handler) -> None:
    from . import saved_measurements  # lazy: import cost

    send_html_response(handler, saved_measurements.render_page(begin_request(handler)["csrf_token"]))


def _get_measurements_data(handler: _Handler) -> JsonAnswer:
    from . import saved_measurements  # lazy: import cost

    try:
        return saved_measurements.build_data(
            sessions_dir=state_paths.sessions_dir(),
            campaign_root=state_paths.DEFAULT_CAMPAIGN_ROOT,
            run_a_id=_query(handler, "a") or None,
            run_b_id=_query(handler, "b") or None,
        )
    except saved_measurements.MeasurementViewRequestError as exc:
        return refusal_envelope(exc), HTTPStatus.BAD_REQUEST
    except EvidenceUnavailable as exc:
        return {**refusal_envelope(exc), "detail": exc.detail}, HTTPStatus.UNPROCESSABLE_ENTITY
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        return _failed(handler, exc)


def _query(handler: _Handler, name: str) -> str:
    return parse_qs(urlparse(handler.path).query).get(name, [""])[0]


def _failed(handler: _Handler, exc: Exception) -> JsonAnswer:
    logger.exception("%s failed", route_path(handler.path))
    return refusal_envelope(exc), HTTPStatus.INTERNAL_SERVER_ERROR


def _poll(handler: _Handler, *, envelope: bool) -> JsonAnswer:
    """The page and the CLI poll here, so both reads also enforce the session's wall-clock
    ceiling. Any failure is a 500 JSON error, not a dead request thread."""
    from . import measurement_page  # lazy: import cost

    try:
        if measurement_volume.drain_past_ceiling() and (run := SLOT.active_run()) is not None:
            # Told, because the drain cleared what the gate could have read by itself: a hold
            # that waits on a slow mover then ends by name, not as an anonymous timeout.
            run.position_gate.note_session_ceiling_expired()
        payload = measurement_page.status(SLOT.snapshot(), _daemon_fault())
        return measurement_page.envelope(payload, _query(handler, "program")) if envelope else payload
    except Exception as exc:  # noqa: BLE001 — route-level 500 net
        return _failed(handler, exc)


def _get_status(handler: _Handler) -> JsonAnswer:
    return _poll(handler, envelope=False)


def _get_envelope(handler: _Handler) -> JsonAnswer:
    return _poll(handler, envelope=True)


def _daemon_fault() -> str | None:
    # A live run started over a restored graph.
    return REASON_GRAPH_RESTORE_FAILED if _graph_restore_failed and SLOT.active_run() is None else None


@json_body
def _post_session(_handler: _Handler, raw: dict[str, Any]) -> dict[str, Any]:
    """Admit a run. It plays only after the first placement."""
    from jasper.active_speaker.run import host  # lazy: import cost
    from jasper.active_speaker.tune.apply.status import conductor_status  # lazy: import cost

    status = conductor_status()
    if measurement_volume.needs_recovery():
        succeeded, recovery = measurement_volume.recover()
        log_event(logger, "correction.crossover_v2_volume_auto_recovery", succeeded=succeeded, recovery=recovery)
    run = host.prepare(raw, status=status, camilla_factory=primary_controller)
    return {"capture": SLOT.stage(run), "staged": run.staged}


@json_body
def _post_position_ready(handler: _Handler, raw: dict[str, Any]) -> dict[str, Any]:
    for key in ("index", "attempt"):
        if key not in raw:
            raise BadRequest(f"{key} is required")
        if type(raw[key]) is not int:  # a bool is an int
            raise BadRequest(f"{key} must be an integer")
    return SLOT.place(raw["index"], raw["attempt"], raw.get("run_id"), idle_hold=handler.idle_hold)


@json_body
def _post_complete(_handler: _Handler, _raw: dict[str, Any]) -> dict[str, Any]:
    """Finish the run with the captures already banked."""
    if (run := SLOT.active_run()) is None:
        raise ValueError("no wired measurement is waiting for an all-spots-measured confirmation right now")
    run.signals.complete.set()
    return {"ok": True}


@json_body
def _post_retake(_handler: _Handler, _raw: dict[str, Any]) -> dict[str, Any]:
    """No index, ever: the executor owns which capture to re-take (ADR-0296)."""
    if (run := SLOT.active_run()) is None:
        raise ValueError("no wired measurement is waiting to re-take a spot right now")
    run.signals.retake.set()
    return {"ok": True}


@json_body
def _post_stop(_handler: _Handler, raw: dict[str, Any]) -> dict[str, Any]:
    reason = raw.get("reason", REASON_USER_STOPPED)
    if reason not in (REASON_USER_STOPPED, *ARM_STOP_REASONS):
        raise BadRequest("unknown capture stop reason")
    return {"capture": SLOT.stop(reason)}


def _post_reset(_handler: _Handler) -> dict[str, Any]:
    """Start over: forget the run. The declaration and the applied tune stay."""
    from . import measurement_page  # lazy: import cost

    SLOT.forget()
    capture = SLOT.snapshot()
    run_state.reset()
    return measurement_page.screen(measurement_page.status(capture, _daemon_fault()))


@json_body
def _post_apply(_handler: _Handler, raw: dict[str, Any]) -> JsonAnswer:
    from jasper.active_speaker.tune.apply.candidate import apply_candidate  # lazy: import cost

    payload = run_async(apply_candidate(
        str(raw.get("expected_candidate_fingerprint") or "").strip(),
        camilla_factory=primary_controller, undo=raw.get("undo") is True,
    ))
    blocked = payload.get("status") in {"blocked", "apply_failed"}
    return payload, HTTPStatus.CONFLICT if blocked else HTTPStatus.OK


def _post_recover_volume(_handler: _Handler) -> JsonAnswer:
    if not measurement_volume.needs_recovery():
        return {"status": "refused", "reason": "crossover_volume_recovery_not_required",
                "error": "The volume is already restored."}, HTTPStatus.CONFLICT
    succeeded, recovery = measurement_volume.recover()
    if succeeded:
        return {"status": "recovered", "recovery": recovery}
    # A deferral is not a failure to recover, so it must not send the household after the audio.
    error = (
        "A measurement still holds the volume. The speaker restores it when that measurement ends."
        if recovery == measurement_volume.RECOVERY_DEFERRED else
        "The speaker could not restore the volume. Stop the music and try again. If that does not help, "
        "open the Status page and press Restart audio."
    )
    return {"status": "refused", "recovery": recovery, "error": error}, HTTPStatus.CONFLICT


#: While the graph restore has failed the daemon still serves. Fader recovery and the stops
#: (neither loads a graph nor plays) are never refused; every other POST, and Start over,
#: retries the restore first. A live run's requests skip the retry.
_NO_RESTORE_RETRY_ROUTES = frozenset({"/crossover/recover-volume", "/crossover/capture-cancel"})
_RECOVERY_ROUTES = _NO_RESTORE_RETRY_ROUTES | {"/crossover/reset"}
#: A signal that names no waiting capture crossed the run's own progress: a conflict (409),
#: not a malformed request (400).
_CONFLICT_ROUTES = frozenset({"/crossover/v2/position-ready", "/crossover/v2/complete", "/crossover/v2/retake"})


def _run_post_route(handler: _Handler, route: RouteFn, path: str) -> JsonAnswer:
    """The seam's guarded-call hook (`post_run`): what each failure of a POST answers."""
    if (_daemon_fault() and path not in _NO_RESTORE_RETRY_ROUTES and not _restore_program_graph()
            and path not in _RECOVERY_ROUTES):
        return refusal_envelope(code=REASON_GRAPH_RESTORE_FAILED), HTTPStatus.CONFLICT
    try:
        return route(handler)
    except ValueError as exc:
        # A refusal or a malformed body is the caller being told no: WARNING. Any other
        # error of an apply is the speaker faulting on its own apply path: ERROR.
        if path == "/crossover/v2/apply" and not isinstance(exc, (BadRequest, CrossoverV2Refused)):
            log_event(logger, "correction.crossover_v2_apply_fault", level=logging.ERROR,
                      error_type=type(exc).__name__, error=str(exc))
        elif path in ("/crossover/v2/session", "/crossover/v2/apply"):
            log_event(logger, "correction.crossover_v2_refused", level=logging.WARNING,
                      route=path, reason=str(exc), code=str(getattr(exc, "code", "") or ""))
        conflict = path in _CONFLICT_ROUTES and not isinstance(exc, BadRequest)
        return refusal_envelope(exc), HTTPStatus.CONFLICT if conflict else HTTPStatus.BAD_REQUEST
    except (OSError, RuntimeError, TypeError) as exc:
        return _failed(handler, exc)


_GET_ROUTES: RouteTable = {
    "/crossover": _get_crossover,
    "/measurements": _get_measurements,
    "/measurements/data": _get_measurements_data,
    "/crossover/status": _get_status,
    "/crossover/envelope": _get_envelope,
}

_POST_ROUTES: RouteTable = {
    "/crossover/capture-cancel": _post_stop,
    "/crossover/reset": _post_reset,
    "/crossover/recover-volume": _post_recover_volume,
    "/crossover/v2/session": _post_session,
    "/crossover/v2/apply": _post_apply,
    # The microphone has reached the position the envelope named: the report of an
    # external driver, or of the person who moves it.
    "/crossover/v2/position-ready": _post_position_ready,
    # The person's confirmation that every spot is measured.
    "/crossover/v2/complete": _post_complete,
    # Re-opens the slot that just completed while the walk still waits on a person.
    "/crossover/v2/retake": _post_retake,
}


def _make_handler_class(
    *, idle_hold: Callable[[str], AbstractContextManager[Any]],
) -> type[_Handler]:
    """`idle_hold` is wrapped in `staticmethod` because a plain function stored as
    a class attribute would receive the handler as its first argument."""

    class _BoundHandler(_Handler):
        get_routes = _GET_ROUTES
        post_routes = _POST_ROUTES
        post_run = _run_post_route

    _BoundHandler.idle_hold = staticmethod(idle_hold)
    return _BoundHandler


def make_server(
    target,
    *, idle_hold: Callable[[str], AbstractContextManager[Any]] = systemd.no_hold,
) -> ThreadingHTTPServer:
    """``idle_hold`` is ``IdleShutdownTracker.hold``: it lets a route keep the
    socket-activated process alive across background work it starts but does not
    await."""
    return systemd.make_http_server(target, _make_handler_class(idle_hold=idle_hold))


async def _restore_protected_neutral_program_graph() -> None:
    """Restore an owned temporary graph while its retained anchor still matches."""

    from jasper.active_speaker.graph.emit.program import protected_neutral_program_origin  # lazy: import cost
    from jasper.active_speaker.capture.wiring import confirm_graph_is_live  # lazy: import cost
    from jasper.active_speaker.capture.session_graph import temporary_graph_anchor  # lazy: import cost

    cam = primary_controller()
    async with dsp_apply.dsp_writer_lock(source="crossover_v2_program_startup_recovery"):
        live = await cam.get_active_config_raw(best_effort=True)
        origin = protected_neutral_program_origin(live)
        scoped_anchor = await temporary_graph_anchor(cam, live) if origin is None else None
        if origin is None and scoped_anchor is None:
            return
        config_path = (
            str(scoped_anchor) if scoped_anchor
            else await cam.get_config_file_path(best_effort=False)
        )
        # "None" is the STRING that reader returns for a null path.
        if not isinstance(config_path, str) or config_path in ("", "None"):
            raise RuntimeError("protected-neutral recovery anchor is unavailable")
        expected = Path(config_path).read_text(encoding="utf-8")
        await cam.set_active_config_raw(expected, best_effort=False)
        await confirm_graph_is_live(cam, expected)
        log_event(
            logger,
            "correction.crossover_v2_program_recovered" if origin is not False
            else "correction.crossover_v2_program_mutated_recovered",
            config_path=config_path,
        )


def _recover_crash_left_session_volume() -> None:
    """Restore the fader a killed run left, through the recovery button's path.

    A SIGKILL, the OOM killer or the watchdog skips the run's ``finally``, and
    CamillaDSP's statefile keeps the run's level. The unit restarts in about
    2 s, and the killed run's own measurement hold lives 60-120 s more. Only
    that hold restores: a jasper-control restart drops holds, a later start
    must not put an old pre-run level over a newer one, and a previous boot's
    plan never meets this boot's hold.

    The plan is read fresh, not through the process's plan, which reads the
    disk once: building that here would hide a plan crash-left after this start.
    """
    plan = session_volume.SessionVolumePlan(
        state_path=session_volume.DEFAULT_SESSION_VOLUME_STATE_PATH,
    )
    if not plan.needs_recovery or plan.unresolved_volume_safety is not None:
        return
    succeeded = False
    hold = read_measurement_hold()
    if hold is None:
        result = "skipped_hold_unreadable"
    elif not hold.get("active"):
        result = "skipped_hold_inactive"
    elif hold.get("owner") != MEASUREMENT_GATE_OWNER:
        result = "skipped_hold_other_owner"
    else:
        succeeded, result = measurement_volume.recover()
    log_event(
        logger,
        "correction.crossover_v2_volume_startup_recovery",
        level=logging.INFO if succeeded else logging.WARNING,
        result=result,
    )


def _recover_crossover_state() -> None:
    """Recover interrupted volume and graph changes before accepting requests."""

    try:
        _recover_crash_left_session_volume()
    except (OSError, RuntimeError, ValueError) as exc:
        log_event(
            logger,
            "correction.crossover_v2_volume_startup_recovery_unavailable",
            level=logging.ERROR,
            reason=type(exc).__name__,
        )

    _restore_program_graph()


def _restore_program_graph() -> bool:
    """Restore an abandoned temporary graph; a failure leaves the daemon in its graph-restore fault."""
    global _graph_restore_failed
    try:
        run_async(_restore_protected_neutral_program_graph(), timeout=15.0)
    except (OSError, RuntimeError, ValueError, CamillaUnavailable) as exc:
        log_event(
            logger,
            "correction.crossover_v2_program_recovery_failed",
            level=logging.ERROR,
            reason=type(exc).__name__,
        )
        _graph_restore_failed = True
        return False
    _graph_restore_failed = False
    return True


def _start(_args, tracker) -> dict[str, Any]:
    # Socket Accept=no + one ExecStart make this the sole recovery owner.
    _recover_crossover_state()
    return {"idle_hold": tracker.hold}


def main(argv: list[str] | None = None) -> int:
    # Crossover applies swap the live graph from this process, so their
    # swap duck needs a canonical target to release to.
    install_env_canonical_target_provider()

    return _wizard_cli.run_wizard_cli(
        "jasper-correction-web",
        "Measurement daemon for the JTS speaker's /sound/ pages",
        8770,
        argv,
        make_server=make_server,
        start=_start,
        configure=configure_logging,
    )


if __name__ == "__main__":
    raise SystemExit(main())
