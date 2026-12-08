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
from jasper.audio_routes.audio_quality import (
    DEFAULT_CONVERTER as _default_audio_converter,
    apply_requested_converter,
    converter_options as _audio_converter_options,
    normalize_converter,
    read_active_converter as _read_active_audio_converter,
    read_state as _read_audio_quality_state,
)
from jasper.platform.doctor_contract import (
    DOCTOR_RESULT_PATH,
    REASON_REFRESH_FAILED,
    REASON_SNAPSHOT_PENDING,
    REASON_SNAPSHOT_UNAVAILABLE,
    CheckResult,
    check_row,
    summarize,
)
from ...fanin.latency_mode import (
    normalize_mode,
    options as _usb_latency_options,
    read_state as _read_usb_latency_state,
    write_requested_mode,
)
from ...local_sources import (
    local_source_audio_refresh_units,
    local_source_park_units,
)
from jasper.platform.log_event import log_event
from jasper.platform.service_units import CAMILLA_SERVICE, JASPER_VOICE_SERVICE
from jasper.platform.source_intent_units import USB_COUPLING_UNIT, unit_action_timeout_sec
from .. import camilla_topology_gate_state
from .. import debug_control
from .. import restart_broker
from .. import state_aggregate
from .. import transport_eligibility
from .. import usb_gadget_forensics
from . import peering as _peering
from ._base import ControlHandlerMixin, logger


# `systemctl` exits 5 when the named unit has no unit file on this box
# (EXIT_NOTINSTALLED; verified against systemd 257 on the lab Pi).
_UNIT_NOT_FOUND_RC = 5

_DIAGNOSTICS_CACHE_TTL_SECONDS = 60.0
# Ceiling on how long a start can be treated as in flight. Sized to
# `TimeoutStartSec=600` in deploy/systemd/jasper-doctor-json.service: systemd
# cannot leave the oneshot activating longer, so an older start is over
# whatever became of it. Within the ceiling the authority is systemd itself
# (`_diagnostics_unit_in_flight`), and a run that lands clears the window
# early — see `_start_diagnostics_refresh`.
_DIAGNOSTICS_REFRESH_WINDOW_SECONDS = 600.0
_diagnostics_refresh_lock = threading.Lock()
_diagnostics_refresh_started_at: float | None = None


def _run_unit_systemctl(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["systemctl", *args],
        check=False,
        capture_output=True,
        text=True,
        timeout=5.0,
    )


def _diagnostics_unit_in_flight() -> bool:
    """Is the doctor oneshot still running? Asked of systemd, not inferred from
    the elapsed time, so a run that died WITHOUT writing a report (OOM-killed,
    crashed) reopens the window on the next request instead of holding it for
    the whole `_DIAGNOSTICS_REFRESH_WINDOW_SECONDS`.

    Unreadable answers hold the window: not knowing must not become a restart
    per request. A `oneshot` reads `activating` while it runs.
    """
    try:
        proc = _run_unit_systemctl(
            "show", "--property=ActiveState", "--value", "jasper-doctor-json.service",
        )
    except (subprocess.SubprocessError, OSError):
        return True
    if proc.returncode != 0:
        return True
    return (proc.stdout or "").strip() in ("activating", "active", "deactivating")


def _start_diagnostics_refresh(
    *,
    snapshot_age_seconds: float | None,
) -> tuple[bool, str]:
    """Start the root doctor oneshot unless one this process started is
    still running. Returns ``(refreshing, error)``, where `refreshing` is
    true only when a start is genuinely in flight."""
    global _diagnostics_refresh_started_at
    now = time.monotonic()
    with _diagnostics_refresh_lock:
        started_at = _diagnostics_refresh_started_at
    # A snapshot younger than the elapsed run is that run's own output: it
    # landed, so the window is over. Systemd is asked only when the cheap
    # checks still allow a run to be in flight, and outside the lock — the
    # probe is a subprocess.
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
    try:
        proc = _run_unit_systemctl(
            "--no-block", "start", "jasper-doctor-json.service",
        )
        error = "" if proc.returncode == 0 else (
            "diagnostics refresh unavailable: "
            + (proc.stderr or "").strip()[:300]
        )
    except (subprocess.SubprocessError, OSError) as e:
        error = f"diagnostics refresh failed: {e}"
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
    except (OSError, json.JSONDecodeError) as e:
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

    A batch is a single ``systemctl`` invocation, so it can only report one
    verdict for the whole set: a unit this profile never installed (a
    streambox without BlueALSA) fails the call, and a real failure hides
    every renderer that did restart. ``--no-block`` returns in milliseconds,
    so the handful of extra calls costs nothing the caller can feel.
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


def _camilla_topology_gate_field(action: str) -> dict[str, Any]:
    """``{"topology_gate": {...}}`` when jasper-camilla's start gate refused.

    The restart is ``--no-block``, so this names the refusal the LAST
    jasper-camilla start hit, not the one this start will hit. That is still
    the fact the operator needs: a topology-gate refusal (ADR-0283) survives a
    restart, so re-pressing the button cannot clear it and a bare 202 would
    report success into a speaker that stays silent. Absent on every other
    action, and absent when the gate did not refuse.
    """
    if action != "restart-audio":
        return {}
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


def _safe_audio_quality_state() -> dict[str, Any]:
    try:
        return _read_audio_quality_state()
    except Exception as e:  # noqa: BLE001
        logger.exception("audio quality state read failed")
        converter = _default_audio_converter
        options = _audio_converter_options()
        meta = next(
            option for option in options if option["converter"] == converter
        )
        try:
            active = _read_active_audio_converter()
        except Exception:  # noqa: BLE001
            active = None
        return {
            "converter": converter,
            "active_converter": active,
            "label": meta["label"],
            "summary": meta["summary"],
            "options": options,
            "error": str(e),
        }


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
        """The park-verdict reader for /system/snapshot: the health sampler's
        cached verdict when it has one, so every row in the payload is the
        same observation; the module's own fail-soft read otherwise, because
        the route must keep answering without a sampler."""
        return getattr(
            self._audio_health_sampler, "transport_park_snapshot", None,
        ) or transport_eligibility.snapshot

    def _get_healthz(self) -> None:
        self._send_json({"ok": True})

    def _get_debug(self) -> None:
        # Runtime debug-logging state for the /system Debug card:
        # per-subsystem on/off + the shared auto-expiry countdown.
        self._send_json(debug_control.snapshot())

    def _get_state(self) -> None:
        # This daemon's own posture for jasper-doctor and ad-hoc `curl | jq`;
        # the dashboard reads /system/snapshot instead. The aggregate builds
        # every key on the wire — nothing is attached here (ADR-0270).
        try:
            state = self._state_response_cache.get_or_compute(
                lambda: asyncio.run(
                    self._collect_state(
                        camilla_host=self._camilla_host,
                        camilla_port=self._camilla_port,
                        voice_socket_path=self._voice_socket_path,
                        # shairport's MPRIS PlaybackStatus from the health
                        # sampler that already holds it, so `/state` runs no
                        # `busctl` of its own (ADR-0233 rules 1 and 2).
                        airplay_playing_snapshot=(
                            None if self._audio_health_sampler is None
                            else self._audio_health_sampler.airplay_playing
                        ),
                        # The same sampler's normalized health contract, and
                        # the payload's `active_source`.
                        audio_health_snapshot=(
                            None if self._audio_health_sampler is None
                            else self._audio_health_sampler.snapshot
                        ),
                    )
                ),
            )
        except Exception as e:  # noqa: BLE001
            logger.exception("/state aggregation failed")
            self._send_json({"error": str(e)}, status=502)
            return
        self._send_json(state)

    def _get_system_snapshot(self) -> None:
        # Snapshot for the /system dashboard. Current values +
        # 60-min ring buffers for the sparklines + build info +
        # home_assistant connection status.
        # Sampler may be None in tests / direct CLI invocation;
        # surface an empty history rather than 500.
        from ..system_metrics import read_build_info  # lazy: test patch boundary (tests/test_system_metrics.py)
        from ...voice.provider_state import read_active_provider  # lazy: import cost, jasper.voice.* stays off control startup

        ha_status = state_aggregate.ha_status(self._ha_status_cache.snapshot)

        def _read_airplay_health() -> Any:
            if self._audio_health_sampler is None:
                return None
            return self._audio_health_sampler.airplay_snapshot()

        def _read_outputd_status() -> Any:
            # The sampler's cached observation when there is one, so this
            # route re-probes nothing (ADR-0233 rule 2); same shaper either way.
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

        payload: dict[str, Any] = {
            "build": _safe("build info", read_build_info),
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
            "audio_quality": _safe_audio_quality_state(),
            "usb_latency": _safe_usb_latency_state(airplay_health),
            "voice_provider": _safe("voice provider", read_active_provider),
            "speaker_name": _safe(
                "speaker name", state_aggregate.speaker_name_section,
            ),
            "home_assistant": ha_status,
            "usb_gadget_forensics": _safe(
                "usb gadget forensics", usb_gadget_forensics.snapshot,
            ),
        }
        self._send_json(payload)

    # jasper-doctor is a ROOT tool (audio/mixer/journal/renderer probes + `sudo -u
    # <renderer> aplay`), and jasper-control is now non-root — running the doctor
    # in-process here would make ~7 hardware checks fail on permissions (false red on
    # the dashboard). So the report is produced by the root jasper-doctor-json.service
    # oneshot, which jasper-control starts via its polkit manage-units grant (the unit
    # is in MANAGED_UNITS). The HTTP path serves the latest cached report immediately
    # and schedules stale/missing refreshes with `systemctl --no-block`, so the
    # dashboard never waits on a live run.
    def _get_system_diagnostics(self) -> None:
        body, read_error = _read_diagnostics_snapshot(
            DOCTOR_RESULT_PATH,
            ttl_seconds=_DIAGNOSTICS_CACHE_TTL_SECONDS,
        )
        if body is None:
            refreshing, refresh_error = _start_diagnostics_refresh(
                snapshot_age_seconds=None,
            )
            if refreshing:
                self._send_json(
                    _diagnostics_placeholder_result(
                        detail=(
                            "diagnostics snapshot not ready yet; "
                            "background refresh started"
                        ),
                        status="warn",
                        reason=REASON_SNAPSHOT_PENDING,
                        refreshing=True,
                    ),
                )
                return
            self._send_json(
                _diagnostics_placeholder_result(
                    detail=(
                        f"diagnostics snapshot unavailable ({read_error}); "
                        f"{refresh_error}"
                    ),
                    status="fail",
                    reason=REASON_SNAPSHOT_UNAVAILABLE,
                    refreshing=False,
                ),
            )
            return

        if body.get("stale"):
            refreshing, refresh_error = _start_diagnostics_refresh(
                snapshot_age_seconds=body.get("cache_age_seconds"),
            )
            body["refreshing"] = refreshing
            if refresh_error:
                _append_diagnostics_refresh_failure(body, refresh_error)
        else:
            body["refreshing"] = False
        self._send_json(body)

    def _post_debug(self) -> None:
        # /system Debug card: raise one subsystem to DEBUG
        # logging. Additive-only + auto-expiring (jasper/
        # debug_mode.py). Daemon subsystems restart to apply;
        # control applies in-process. Non-blocking — the card's
        # "Applying…" state is just UX.
        body = self._read_json()
        subsystem = str(body.get("subsystem") or "")
        enabled = body.get("enabled")
        if not isinstance(enabled, bool):
            self._send_json(
                {"error": "enabled must be a boolean"},
                status=400,
            )
            return
        try:
            _state, restart_result = debug_control.set_debug(subsystem, enabled)
        except ValueError as e:
            self._send_json({"error": str(e)}, status=400)
            return
        except (OSError, subprocess.SubprocessError) as e:
            self._send_json(
                {"error": f"debug toggle failed: {e}"},
                status=502,
            )
            return
        if restart_result is not None and not restart_result.get("ok"):
            # debug.env is already written: the flag IS on, only its restart
            # is missing. Without this the card reads the refusal as "nothing
            # happened" and shows the toggle back off.
            self._send_refused(
                error=(
                    f"The {subsystem} debug flag was saved, but its "
                    "restart could not be scheduled."
                ),
                code="debug_restart_failed",
                intent_saved=True,
            )
            return
        log_event(
            logger,
            "debug.toggle",
            subsystem=subsystem,
            enabled=enabled,
            client=self.address_string(),
        )
        self._send_json(debug_control.snapshot(), status=202)
        return

    def _post_usb_forensics(self) -> None:
        body = self._read_json()
        action = str(body.get("action") or "")
        try:
            if action == "set_enabled":
                if not isinstance(body.get("enabled"), bool):
                    self._send_json(
                        {"error": "enabled must be a boolean"},
                        status=400,
                    )
                    return
                result = usb_gadget_forensics.set_enabled(body["enabled"])
            else:
                result = usb_gadget_forensics.request(action)
        except ValueError as e:
            self._send_json({"error": str(e)}, status=409)
            return
        except OSError as e:
            self._send_json(
                {"error": f"USB forensics request failed: {e}"},
                status=502,
            )
            return
        log_event(
            logger,
            "usb_gadget.forensics_request",
            action=action,
            client=self.address_string(),
        )
        self._send_json(result, status=202 if action != "set_enabled" else 200)
        return

    def _post_system_audio_quality(self) -> None:
        body = self._read_json()
        if not isinstance(body, dict):
            self._send_json(
                {"error": "invalid request body: expected JSON object"},
                status=400,
            )
            return
        raw_converter = body.get("converter")
        if not isinstance(raw_converter, str) or not raw_converter.strip():
            self._send_json(
                {"error": "converter is required"},
                status=400,
            )
            return
        try:
            converter = normalize_converter(raw_converter)
        except ValueError as e:
            self._send_json({"error": str(e)}, status=400)
            return
        try:
            state = apply_requested_converter(converter)
        except (OSError, subprocess.SubprocessError) as e:
            logger.exception("audio quality apply failed")
            self._send_json(
                {"error": f"audio quality apply failed: {e}"},
                status=502,
            )
            return
        # Refresh active renderers without resurrecting sources the
        # household explicitly disabled in /sources/.
        groups = _try_restart_each(
            LOCAL_SOURCE_AUDIO_REFRESH_UNITS, reason="audio_quality",
        )
        if groups["failed_units"]:
            self._send_refused(
                error=(
                    "Conversion quality was saved, but the music "
                    "renderer restart could not be scheduled."
                ),
                code="audio_quality_restart_failed",
                intent_saved=True,
                action="audio-quality",
                audio_quality=state,
                **groups,
            )
            return
        log_event(
            logger,
            "audio_quality.set",
            converter=converter,
            client=self.address_string(),
        )
        self._send_accepted(
            action="audio-quality",
            audio_quality=state,
            **groups,
        )
        return

    def _post_system_usb_latency(self) -> None:
        body = self._read_json()
        if not isinstance(body, dict):
            self._send_json(
                {"error": "invalid request body: expected JSON object"},
                status=400,
            )
            return
        raw_mode = body.get("mode")
        if not isinstance(raw_mode, str) or not raw_mode.strip():
            self._send_json({"error": "mode is required"}, status=400)
            return
        try:
            mode = normalize_mode(raw_mode)
        except ValueError as e:
            self._send_json({"error": str(e)}, status=400)
            return
        try:
            write_requested_mode(mode)
        except OSError as e:
            logger.exception("USB latency apply failed")
            self._send_json(
                {
                    "error": f"USB latency apply failed: {e}",
                    "selected_mode": mode,
                },
                status=502,
            )
            return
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
            self._send_refused(
                error=result.get("error") or result.get("stderr") or f"rc={result.get('rc')}",
                code="usb_latency_apply_failed",
                selected_mode=mode,
            )
            return
        _mark_usb_latency_applying(mode)
        log_event(
            logger,
            "usb_latency.set",
            mode=mode,
            client=self.address_string(),
        )
        self._send_json({"ok": True, "action": "usb-latency", "mode": mode})
        return

    def _post_system_action(self) -> None:
        # Broker refusal answers 502 with a `code`; broker ok answers 202 —
        # the job is enqueued, and /state observes what actually came back.
        # reboot/poweroff answer 202 too: the broker spawns them detached, so
        # there is never a verdict to wait for.
        #
        # Risk model: LAN-local + browser-origin guard
        # (consistent with the wizards). Anyone already on the
        # trusted WiFi can trigger these; the dashboard's
        # confirm dialogs are UX, not security.
        parked = _peering.pair_follower_leader_addr() is not None
        restart_units: list[str] = []
        try_restart_units: list[str] = []
        if self.path == "/system/restart/voice":
            units = [JASPER_VOICE_SERVICE]
            action = "restart-voice"
            log_event(logger, "system.action", action=action, units=",".join(units), client=self.address_string())
            outcome = restart_voice_daemon().outcome
            if outcome is RestartOutcome.REFUSED:
                self._send_refused(error="The restart could not be scheduled.", code="system_restart_failed",
                    action=action, units=units, failed_verb="restart", accepted_units=[], skipped_units=[],
                    failed_units=units)
            elif outcome is RestartOutcome.SKIPPED:
                self._send_json({"error": "The assistant is not active on this speaker; no restart was sent.",
                    "code": "voice_restart_skipped", "action": action, "restart": outcome.value,
                    "units": units, "accepted_units": [], "skipped_units": units, "failed_units": []}, status=409)
            else:
                self._send_accepted(action=action, units=units, restart=outcome.value,
                    accepted_units=units, skipped_units=[], failed_units=[])
            return
        if self.path == "/system/restart/audio":
            restart_units = list(CORE_AUDIO_RESTART_UNITS)
            try_restart_units = list(LOCAL_SOURCE_AUDIO_REFRESH_UNITS)
            if parked:
                # Restart only the units the follower profile keeps
                # alive — derived from the local-source lifecycle
                # registry so it cannot drift from follower parking.
                parked_units = set(local_source_park_units())
                try_restart_units = [
                    u for u in try_restart_units if u not in parked_units
                ]
            units = restart_units + try_restart_units
            action = "restart-audio"
        elif self.path == "/system/reboot":
            units = []  # systemctl reboot — no units
            action = "reboot"
        else:
            # Reboot's terminal sibling: the speaker stays off until
            # someone re-plugs power. It exists so a household changing
            # hardware has a graceful alternative to yanking the cord,
            # which can leave the NetworkManager keyfile unwritten.
            units = []  # systemctl poweroff — no units
            action = "poweroff"
        # Audit BEFORE the action: reboot/poweroff take the system down, so
        # a log-after might never flush. This is the line that
        # distinguishes a dashboard-triggered restart/reboot/poweroff from a
        # watchdog or crash reset when debugging "the speaker restarted on
        # its own" (see AGENTS.md). No secrets — action + units + requester.
        log_event(
            logger,
            "system.action",
            action=action,
            units=",".join(units) or "-",
            client=self.address_string(),
        )
        if action in ("reboot", "poweroff"):
            result = restart_broker.manage_units(
                verb=action, reason=action,
            )
            if not result.get("ok"):
                self._send_refused(
                    error=f"The {action} could not be scheduled.",
                    code="system_restart_failed",
                    action=action,
                    failed_verb=action,
                )
                return
        # Start-after-stop semantics for core services, as one batch: every
        # profile installs them, so a refusal is a real failure.
        accepted: list[str] = []
        if restart_units:
            result = restart_broker.manage_units(
                *restart_units, verb="restart", reason=action,
                no_block=True, timeout=5.0,
            )
            if not result.get("ok"):
                self._send_refused(
                    error="The restart could not be scheduled.",
                    code="system_restart_failed",
                    action=action,
                    units=units,
                    failed_verb="restart",
                    accepted_units=accepted,
                    skipped_units=[],
                    failed_units=restart_units,
                )
                return
            accepted = list(restart_units)
        # Local source daemons use try-restart so a dashboard audio restart
        # never turns on a source the household disabled in /sources/ (USB
        # would otherwise re-advertise its gadget).
        groups = _try_restart_each(try_restart_units, reason=action)
        groups["accepted_units"] = accepted + groups["accepted_units"]
        if groups["failed_units"]:
            self._send_refused(
                error="The restart could not be scheduled.",
                code="system_restart_failed",
                action=action,
                units=units,
                failed_verb="try-restart",
                **groups,
            )
            return
        self._send_accepted(
            action=action, units=units, **groups,
            **_camilla_topology_gate_field(action),
        )
        return
