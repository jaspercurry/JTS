# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""HTTP routes for the system control-plane concern."""

from __future__ import annotations

import asyncio
import json
import os
import subprocess
import threading
import time
from typing import Any, Callable, Iterable

from jasper.control.service_restart import RestartOutcome, restart_voice_daemon
from jasper.platform.doctor_contract import (
    DOCTOR_RESULT_PATH,
    REASON_REFRESH_FAILED,
    REASON_SNAPSHOT_PENDING,
    REASON_SNAPSHOT_UNAVAILABLE,
    CheckResult,
    check_row,
    summarize,
)
from ...route.latency_mode import (
    normalize_mode,
    options as _usb_latency_options,
    read_state as _read_usb_latency_state,
    write_requested_mode,
)
from ...local_sources.registry import (
    local_source_audio_refresh_units,
    local_source_park_units,
)
from jasper.identity.install_profile import BUILD_MANIFEST_FILE
from jasper.platform import systemd_probe
from jasper.platform.env_file import read_env_file
from jasper.platform.http_json import JsonAnswer, Refused
from jasper.platform.log_event import log_event
from jasper.platform.service_units import CAMILLA_SERVICE, JASPER_VOICE_SERVICE
from jasper.platform.source_intent_units import USB_COUPLING_UNIT, unit_action_timeout_sec
from jasper.camilla import topology_gate_state as camilla_topology_gate_state
from .. import debug_control
from .. import reboot_record
from jasper.platform import restart_broker
from .. import state_aggregate
from .. import transport_eligibility
from . import peering as _peering
from ._base import ControlHandlerMixin, accepted, logger, refusing_failure


# `systemctl` exits 5 when the named unit has no unit file on this box
# (EXIT_NOTINSTALLED; verified against systemd 257 on the lab Pi).
_UNIT_NOT_FOUND_RC = 5

_DIAGNOSTICS_UNIT = "jasper-doctor-json.service"
_DIAGNOSTICS_CACHE_TTL_SECONDS = 60.0
# Ceiling on how long a start can be treated as in flight: `TimeoutStartSec=600`
# in deploy/systemd/jasper-doctor-json.service, past which systemd ends the
# oneshot. A run that lands or dies clears the window early.
_DIAGNOSTICS_REFRESH_WINDOW_SECONDS = 600.0
_diagnostics_refresh_lock = threading.Lock()
_diagnostics_refresh_started_at: float | None = None


def _diagnostics_unit_in_flight() -> bool:
    """Is the doctor oneshot still running? Asked of systemd, so a run that died
    WITHOUT writing a report reopens the window on the next request.

    Unreadable answers hold the window: not knowing must not become a restart
    per request. A `oneshot` reads `activating` while it runs.
    """
    state = systemd_probe.unit_state(
        "is-active", _DIAGNOSTICS_UNIT, timeout=5.0,
    )
    if not state.word:
        return True
    return state.word in ("activating", "active", "deactivating")


def _start_diagnostics_refresh(
    *,
    snapshot_age_seconds: float | None,
) -> tuple[bool, str]:
    """Start the root doctor oneshot unless one this process started is still
    running. ``(refreshing, error)``: `refreshing` is true only when a start is
    in flight."""
    global _diagnostics_refresh_started_at
    now = time.monotonic()
    with _diagnostics_refresh_lock:
        started_at = _diagnostics_refresh_started_at
    # A snapshot younger than the elapsed run is that run's own output: the
    # window is over. The systemd probe is a subprocess, so it runs last and
    # outside the lock.
    if started_at is not None:
        elapsed = now - started_at
        if (
            elapsed < _DIAGNOSTICS_REFRESH_WINDOW_SECONDS
            and (snapshot_age_seconds is None or snapshot_age_seconds > elapsed)
            and _diagnostics_unit_in_flight()
        ):
            return True, ""
    with _diagnostics_refresh_lock:
        _diagnostics_refresh_started_at = now
    result = restart_broker.manage_units(
        _DIAGNOSTICS_UNIT, verb="start", reason="diagnostics refresh",
    )
    error = "" if result.get("ok") else (
        "diagnostics refresh unavailable: "
        + str(
            result.get("error") or result.get("stderr") or f"rc={result.get('rc')}"
        )[:300]
    )
    if error:
        with _diagnostics_refresh_lock:
            _diagnostics_refresh_started_at = None
    return not error, error


def _diagnostics_placeholder_result(
    *,
    detail: str,
    status: str,
    reason: str,
    refreshing: bool,
) -> dict[str, Any]:
    result = CheckResult("jasper-doctor", status, detail, reason=reason)
    counts = summarize([result])
    return {
        "fails": counts["fails"],
        "warns": counts["warns"],
        "generated_at_epoch": None,
        "duration_sec": None,
        "cache_age_seconds": None,
        "stale": True,
        "refreshing": refreshing,
        "results": [check_row(result)],
    }


def _append_diagnostics_refresh_failure(
    body: dict[str, Any],
    refresh_error: str,
) -> None:
    row = check_row(CheckResult(
        "jasper-doctor refresh",
        "fail",
        refresh_error,
        reason=REASON_REFRESH_FAILED,
    ))
    results = body.get("results")
    if isinstance(results, list):
        results.append(row)
    else:
        body["results"] = [row]
    try:
        body["fails"] = int(body.get("fails", 0)) + 1
    except (TypeError, ValueError):
        body["fails"] = 1
    body["refresh_error"] = refresh_error


def _read_diagnostics_snapshot(
    result_path: str,
    *,
    ttl_seconds: float,
) -> tuple[dict[str, Any] | None, str]:
    try:
        stat = os.stat(result_path)
        with open(result_path, encoding="utf-8") as f:
            body = json.load(f)
    except (OSError, ValueError) as e:
        return None, str(e)
    if not isinstance(body, dict):
        return None, "diagnostics result was not a JSON object"
    generated_at = body.get("generated_at_epoch")
    if not isinstance(generated_at, (int, float)):
        generated_at = stat.st_mtime
        body["generated_at_epoch"] = generated_at
    age = max(0.0, time.time() - generated_at)
    body["cache_age_seconds"] = round(age, 3)
    body["stale"] = age > ttl_seconds
    body.setdefault("refreshing", False)
    return body, ""


def _try_restart_each(
    units: Iterable[str],
    *,
    reason: str,
) -> dict[str, list[str]]:
    """``try-restart`` one unit per call, grouped by what systemd answered.

    One batch reports one verdict: a unit this profile never installed (a
    streambox without BlueALSA) would fail it, and a real failure would hide
    every renderer that did restart.
    """
    groups: dict[str, list[str]] = {
        "accepted_units": [],
        "skipped_units": [],
        "failed_units": [],
    }
    for unit in units:
        result = restart_broker.manage_units(
            unit, verb="try-restart", reason=reason, no_block=True, timeout=5.0,
        )
        if result.get("ok"):
            groups["accepted_units"].append(unit)
        elif result.get("rc") == _UNIT_NOT_FOUND_RC:
            groups["skipped_units"].append(unit)
        else:
            groups["failed_units"].append(unit)
    return groups


def _restart_refused(action: str, **fields: Any) -> Refused:
    return Refused(
        "The restart could not be scheduled.", 502, "system_restart_failed",
        action=action, **fields,
    )


def _camilla_topology_gate_field() -> dict[str, Any]:
    """``{"topology_gate": {...}}`` when jasper-camilla's start gate refused.

    The restart is ``--no-block``, so this names the refusal the LAST start hit.
    A topology-gate refusal (ADR-0283) survives a restart: a bare 202 would
    report success for a speaker that stays silent.
    """
    state = _safe("topology gate", camilla_topology_gate_state.snapshot, {})
    if not isinstance(state, dict) or not state.get("refused"):
        return {}
    return {
        "topology_gate": {
            key: state.get(key)
            for key in ("reason", "detail", "action", "re_arm", "refused_utc")
        }
    }


def _safe(label: str, read: Callable[[], Any], fallback: Any = None) -> Any:
    try:
        return read()
    except Exception:  # noqa: BLE001
        logger.exception("%s snapshot failed", label)
        return fallback


CORE_AUDIO_RESTART_UNITS = [CAMILLA_SERVICE]
LOCAL_SOURCE_AUDIO_REFRESH_UNITS = list(local_source_audio_refresh_units())

_USB_LATENCY_APPLY_GRACE_SEC = 30.0
_usb_latency_applying: tuple[str, float] | None = None


def _mark_usb_latency_applying(mode: str) -> None:
    global _usb_latency_applying
    _usb_latency_applying = (mode, time.monotonic() + _USB_LATENCY_APPLY_GRACE_SEC)


def _usb_latency_applying_mode() -> str | None:
    global _usb_latency_applying
    current = _usb_latency_applying
    if current is None:
        return None
    if current[1] <= time.monotonic():
        _usb_latency_applying = None
        return None
    return current[0]


def _safe_usb_latency_state(airplay_health: Any = None) -> dict[str, Any]:
    global _usb_latency_applying
    try:
        applying_mode = _usb_latency_applying_mode()
        state = _read_usb_latency_state(
            airplay_health,
            applying_mode=applying_mode,
        )
        if applying_mode is not None and state.get("state") != "applying":
            if (
                _usb_latency_applying is not None
                and _usb_latency_applying[0] == applying_mode
            ):
                _usb_latency_applying = None
        return state
    except Exception as e:  # noqa: BLE001
        logger.exception("USB latency state read failed")
        return {
            "selected_mode": "low",
            "applied_mode": None,
            "effective_mode": None,
            "state": "error",
            "detail": "USB latency state could not be read.",
            "error": str(e),
            "live_buffer_frames": None,
            "live_buffer_ms": None,
            "options": _usb_latency_options(),
        }


class SystemRoutes(ControlHandlerMixin):
    def _transport_park_reader(self) -> Callable[[], dict[str, Any]]:
        """The health sampler's cached park verdict when it has one, so every row
        in the payload is the same observation; else a fail-soft read."""
        return getattr(
            self._audio_health_sampler, "transport_park_snapshot", None,
        ) or transport_eligibility.snapshot

    def _get_healthz(self) -> JsonAnswer:
        return {"ok": True}

    def _get_debug(self) -> JsonAnswer:
        return debug_control.snapshot()

    def _get_state(self) -> JsonAnswer:
        # For jasper-doctor and ad-hoc `curl | jq`; the dashboard reads
        # /system/snapshot. Nothing is attached here: the aggregate builds every
        # key on the wire (ADR-0270).
        with refusing_failure("/state aggregation"):
            return self._state_response_cache.get_or_compute(
                lambda: asyncio.run(
                    state_aggregate.get_state(
                        voice_socket_path=self._voice_socket_path,
                        audio_health_snapshot=(
                            None if self._audio_health_sampler is None
                            else self._audio_health_sampler.snapshot
                        ),
                    )
                ),
            )

    def _get_system_snapshot(self) -> JsonAnswer:
        # Without a sampler (tests, direct CLI) surface an empty history rather
        # than a 500.
        from ...voice.catalog import provider_label  # lazy: import cost
        from ...voice.provider_state import read_active_provider  # lazy: import cost, jasper.voice.* stays off control startup

        ha_status = state_aggregate.ha_status(self._ha_status_cache.snapshot)

        def _read_airplay_health() -> Any:
            if self._audio_health_sampler is None:
                return None
            return self._audio_health_sampler.airplay_snapshot()

        def _read_outputd_status() -> Any:
            # The sampler's cached observation when there is one (ADR-0233
            # rule 2); same shaper either way.
            cached = getattr(self._audio_health_sampler, "outputd_snapshot", None)
            if cached is None:
                return asyncio.run(state_aggregate.outputd_status())
            return state_aggregate.outputd_section(cached())

        airplay_health = _safe("airplay health", _read_airplay_health)
        outputd_status = _safe("outputd status", _read_outputd_status)
        audio_health = _safe(
            "audio health",
            lambda: (
                None if self._audio_health_sampler is None
                else self._audio_health_sampler.snapshot()
            ),
        )
        park_reader = self._transport_park_reader()
        voice_provider = _safe("voice provider", read_active_provider)

        return {
            "build": _safe("build info", lambda: read_env_file(BUILD_MANIFEST_FILE)),
            "transport_park": _safe("transport park", park_reader),
            "metrics": (
                self._sampler.snapshot() if self._sampler is not None else None
            ),
            "audio_health": audio_health,
            "active_speaker_output_safety": _safe(
                "active speaker output safety",
                lambda: state_aggregate.active_speaker_output_safety_snapshot(
                    airplay_health,
                ),
            ),
            "outputd": outputd_status,
            "usb_latency": _safe_usb_latency_state(airplay_health),
            "voice_provider": voice_provider,
            "voice_provider_label": provider_label(voice_provider or ""),
            "speaker_name": _safe(
                "speaker name", state_aggregate.speaker_name_section,
            ),
            "home_assistant": ha_status,
        }

    # jasper-doctor needs root (audio/mixer/journal probes, `sudo -u <renderer>
    # aplay`), which this process does not have. So the root
    # jasper-doctor-json.service oneshot writes the report, and HTTP serves the
    # latest cached one while a stale one is refreshed in the background.
    def _get_system_diagnostics(self) -> JsonAnswer:
        body, read_error = _read_diagnostics_snapshot(
            DOCTOR_RESULT_PATH,
            ttl_seconds=_DIAGNOSTICS_CACHE_TTL_SECONDS,
        )
        if body is None:
            refreshing, refresh_error = _start_diagnostics_refresh(
                snapshot_age_seconds=None,
            )
            if refreshing:
                return _diagnostics_placeholder_result(
                    detail=(
                        "diagnostics snapshot not ready yet; "
                        "background refresh started"
                    ),
                    status="warn",
                    reason=REASON_SNAPSHOT_PENDING,
                    refreshing=True,
                )
            return _diagnostics_placeholder_result(
                detail=(
                    f"diagnostics snapshot unavailable ({read_error}); "
                    f"{refresh_error}"
                ),
                status="fail",
                reason=REASON_SNAPSHOT_UNAVAILABLE,
                refreshing=False,
            )

        if body.get("stale"):
            refreshing, refresh_error = _start_diagnostics_refresh(
                snapshot_age_seconds=body.get("cache_age_seconds"),
            )
            body["refreshing"] = refreshing
            if refresh_error:
                _append_diagnostics_refresh_failure(body, refresh_error)
        else:
            body["refreshing"] = False
        return body

    def _post_debug(self) -> JsonAnswer:
        # Raise one subsystem to DEBUG logging; auto-expires. Daemon subsystems
        # restart to apply, control applies in-process.
        body = self._read_json()
        subsystem = str(body.get("subsystem") or "")
        enabled = body.get("enabled")
        if not isinstance(enabled, bool):
            raise Refused("enabled must be a boolean")
        try:
            _state, restart_result = debug_control.set_debug(subsystem, enabled)
        except ValueError as e:
            raise Refused(str(e)) from e
        except (OSError, subprocess.SubprocessError) as e:
            raise Refused(f"debug toggle failed: {e}", 502) from e
        if restart_result is not None and not restart_result.get("ok"):
            # debug.env is already written: the flag IS on, only its restart is
            # missing. Without this the card would show the toggle back off.
            raise Refused(
                f"The {subsystem} debug flag was saved, but its "
                "restart could not be scheduled.",
                502, "debug_restart_failed", intent_saved=True,
            )
        log_event(
            logger,
            "debug.toggle",
            subsystem=subsystem,
            enabled=enabled,
            client=self.address_string(),
        )
        return debug_control.snapshot(), 202

    def _post_system_usb_latency(self) -> JsonAnswer:
        raw_mode = self._read_json().get("mode")
        if not isinstance(raw_mode, str) or not raw_mode.strip():
            raise Refused("mode is required")
        try:
            mode = normalize_mode(raw_mode)
        except ValueError as e:
            raise Refused(str(e)) from e
        try:
            write_requested_mode(mode)
        except OSError as e:
            logger.exception("USB latency apply failed")
            raise Refused(
                f"USB latency apply failed: {e}", 502, selected_mode=mode,
            ) from e
        # Through the unit, never in-process: its pass reads the saved mode
        # under the entry lock and the install fence (#5868).
        result = restart_broker.manage_units(
            USB_COUPLING_UNIT,
            verb="start",
            reason="usb_latency_mode",
            no_block=False,
            timeout=unit_action_timeout_sec(USB_COUPLING_UNIT, "start"),
        )
        if not result.get("ok"):
            raise Refused(
                result.get("error") or result.get("stderr") or f"rc={result.get('rc')}",
                502, "usb_latency_apply_failed", selected_mode=mode,
            )
        _mark_usb_latency_applying(mode)
        log_event(
            logger,
            "usb_latency.set",
            mode=mode,
            client=self.address_string(),
        )
        return {"ok": True, "action": "usb-latency", "mode": mode}

    # The system actions. Broker refusal answers 502 with a `code`; broker ok
    # answers 202: the job is enqueued, or, for reboot/poweroff, spawned detached.
    #
    # Risk model: LAN-local + browser-origin guard, as the wizards. Anyone on
    # the trusted WiFi can trigger these; the dashboard's confirm dialogs are
    # UX, not security.

    def _log_system_action(self, action: str, units: list[str]) -> None:
        """Audit BEFORE the action: reboot/poweroff may never flush a log written
        after it. This line tells a dashboard-triggered restart from a watchdog
        or crash reset. No secrets: action + units + requester."""
        log_event(
            logger,
            "system.action",
            action=action,
            units=",".join(units) or "-",
            client=self.address_string(),
        )

    def _post_restart_voice(self) -> JsonAnswer:
        units = [JASPER_VOICE_SERVICE]
        action = "restart-voice"
        self._log_system_action(action, units)
        outcome = restart_voice_daemon().outcome
        if outcome is RestartOutcome.REFUSED:
            raise _restart_refused(
                action, units=units, failed_verb="restart",
                accepted_units=[], skipped_units=[], failed_units=units,
            )
        if outcome is RestartOutcome.SKIPPED:
            raise Refused(
                "The assistant is not active on this speaker; no restart was sent.",
                409, "voice_restart_skipped",
                action=action, restart=outcome.value,
                units=units, accepted_units=[], skipped_units=units, failed_units=[],
            )
        return accepted(
            action=action, units=units, restart=outcome.value,
            accepted_units=units, skipped_units=[], failed_units=[],
        )

    def _post_restart_audio(self) -> JsonAnswer:
        restart_units = list(CORE_AUDIO_RESTART_UNITS)
        try_restart_units = list(LOCAL_SOURCE_AUDIO_REFRESH_UNITS)
        if _peering.pair_follower_leader_addr() is not None:
            # Derived from the local-source lifecycle registry so it cannot
            # drift from follower parking.
            parked_units = set(local_source_park_units())
            try_restart_units = [
                u for u in try_restart_units if u not in parked_units
            ]
        units = restart_units + try_restart_units
        action = "restart-audio"
        self._log_system_action(action, units)
        # One batch: every profile installs these units, so a refusal is a real
        # failure.
        result = restart_broker.manage_units(
            *restart_units, verb="restart", reason=action,
            no_block=True, timeout=5.0,
        )
        if not result.get("ok"):
            raise _restart_refused(
                action, units=units, failed_verb="restart",
                accepted_units=[], skipped_units=[], failed_units=restart_units,
            )
        # try-restart, so an audio restart never turns on a source the household
        # disabled in /sources/ (USB would re-advertise its gadget).
        groups = _try_restart_each(try_restart_units, reason=action)
        groups["accepted_units"] = restart_units + groups["accepted_units"]
        if groups["failed_units"]:
            raise _restart_refused(
                action, units=units, failed_verb="try-restart", **groups,
            )
        return accepted(
            action=action, units=units, **groups, **_camilla_topology_gate_field(),
        )

    def _post_reboot(self) -> JsonAnswer:
        return self._power_action("reboot")

    def _post_poweroff(self) -> JsonAnswer:
        # The speaker stays off until someone re-plugs power. A graceful
        # alternative to yanking the cord, which can leave the
        # NetworkManager keyfile unwritten.
        return self._power_action("poweroff")

    def _power_action(self, action: str) -> JsonAnswer:
        self._log_system_action(action, [])
        reboot_record.write(reboot_record.CAUSE_REQUESTED, action)
        result = restart_broker.manage_units(verb=action, reason=action)
        if not result.get("ok"):
            reboot_record.clear()
            raise Refused(
                f"The {action} could not be scheduled.",
                502, "system_restart_failed", action=action, failed_verb=action,
            )
        return accepted(
            action=action, units=[], accepted_units=[], skipped_units=[], failed_units=[],
        )
