# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""HTTP routes for the aec control-plane concern."""

from __future__ import annotations

import logging
import subprocess
import threading
import time
from typing import Any, cast

from jasper.service_state import wake_models
from jasper.platform.log_event import log_event
from jasper.platform.service_units import JASPER_VOICE_SERVICE, start_for_change
from jasper.audio_routes.usb_mic import (
    read_usb_mic_leg,
    usb_mic_leg_choices,
    write_usb_mic_enabled,
    write_usb_mic_leg,
)
from .. import aec_endpoints
from .. import restart_broker
from ._base import ControlHandlerMixin, logger


_USB_MIC_APPLY_UNIT = "jasper-usbmic-apply.service"
_maintenance_logger = logging.getLogger(aec_endpoints.__name__)
# These kicks and the AEC-bridge restart answer a
# POST jasper-web proxies with a `proxy_post` timeout
# (wake_setup._AEC_BROKER_KICK_PROXY_TIMEOUT_SEC, 15 s) sized to clear two
# broker legs at this bound plus the broker's client socket margin
# (source_intent_units._CLIENT_SOCKET_MARGIN_SEC, 5 s each) -- 2 * (2 + 5) = 14 s.
# A `--no-block` systemctl call itself returns in ms regardless of this
# bound; keep it small so raising the proxy timeout does not have to chase a
# larger one here.
_ONESHOT_KICK_TIMEOUT_SEC = 2.0


def _reset_then_schedule(
    unit: str,
    verb: str,
    *,
    reason: str,
    event_prefix: str,
    reset: bool = True,
    extra_fields: dict[str, Any] | None = None,
) -> bool:
    """Unloaded oneshots can reject reset-failed (#3237); only the start verdict
    decides whether the action was queued. START_ONLY units forbid reset-failed
    and have no crash budget to clear.
    """
    if reset:
        resp = restart_broker.reset_then_manage(
            unit,
            verb=verb,
            reason=reason,
            no_block=True,
            timeout=_ONESHOT_KICK_TIMEOUT_SEC,
            reset_timeout=_ONESHOT_KICK_TIMEOUT_SEC,
        )
    else:
        resp = restart_broker.manage_units(
            unit,
            verb=verb,
            reason=reason,
            no_block=True,
            timeout=_ONESHOT_KICK_TIMEOUT_SEC,
        )
    if not resp.get("ok"):
        log_event(
            _maintenance_logger,
            f"{event_prefix}_failed",
            unit=unit,
            phase="enqueue",
            error=str(resp.get("error") or f"rc={resp.get('rc')}"),
            level=logging.ERROR,
        )
        return False
    log_event(
        _maintenance_logger,
        f"{event_prefix}_scheduled",
        unit=unit,
        **(extra_fields or {}),
    )
    return True


def _schedule_usb_gadget_recompose() -> bool:
    """Hand delayed, debounced apply to systemd before returning to the client.

    Restarting an already-running oneshot cancels its 350 ms grace sleep and
    begins it again, so rapid switch changes naturally debounce.  Unlike an
    in-process Timer, the durable intent's apply job survives jasper-control
    exiting after this request.
    """

    return _reset_then_schedule(
        _USB_MIC_APPLY_UNIT,
        "restart",
        reason="usb_mic_recompose",
        event_prefix="usb_mic.recompose",
        extra_fields={"grace_ms": 350, "max_attempts": 4},
    )


def _aec_commission_running() -> bool:
    return aec_endpoints.unit_active(aec_endpoints.AEC_COMMISSION_SERVICE)


def _start_aec_commission() -> bool:
    """Hand the audible re-commissioning run to systemd before returning.

    ``--no-block``: the run takes minutes and the browser only needs the job
    accepted — the /aec poll's ``commission.running`` probe tracks the rest.
    No reset-failed leg: ``jasper-aec-commission.service`` is a START_ONLY
    broker unit (no crash budget of its own to protect), and the broker
    denies ``reset-failed`` against it anyway.
    """
    return _reset_then_schedule(
        aec_endpoints.AEC_COMMISSION_SERVICE,
        "start",
        reason="aec_commission_start",
        event_prefix="aec_commission.start",
        reset=False,
    )


def _start_xvf_firmware_update() -> None:
    unit = aec_endpoints.XVF_FIRMWARE_UPDATE_SERVICE
    if rc := start_for_change(unit, no_block=True, timeout=5.0):
        raise subprocess.CalledProcessError(rc, ["systemctl", "start", unit])


_USB_MIC_LEG_APPLY_COALESCE_SECONDS = 5.0
_usb_mic_leg_apply_lock = threading.Lock()
_usb_mic_leg_apply_pending: tuple[str, float] | None = None
# Serializes POST /aec/commission's check-then-start across
# ThreadingHTTPServer workers, so two clicks cannot both pass the is-active
# probe before either start lands.
_aec_commission_start_lock = threading.Lock()


def _commission_start_body(*, running: bool) -> dict[str, Any]:
    """The `commission` object on a start refusal: no run's verdict to report.

    Same keys as GET /aec's, so one client-side reader handles both.
    """
    return {"running": running, "state": "", "detail": ""}


class AecRoutes(ControlHandlerMixin):
    def _get_aec(self) -> None:
        # AEC bridge state + per-leg config + wake threshold.
        # Threshold is read from wake_model.env — the same
        # file the /assistant/wake/ form save writes the model into, so
        # both controls stay in sync without sharing code.
        self._send_json(aec_endpoints.aec_full_status())

    def _post_aec_usb_mic(self) -> None:
        # Persist intent before descriptor mutation. The gadget restart is
        # delayed very slightly so a request arriving over its own USB-NCM
        # link can receive this response before re-enumeration drops that
        # link for a few seconds.
        body = self._read_json()
        enabled = body.get("enabled")
        if not isinstance(enabled, bool):
            self._send_json(
                {"error": "enabled must be a boolean"},
                status=400,
            )
            return
        current = aec_endpoints.aec_full_status()
        usb_mic = current.get("usb_mic") or {}
        if enabled and not bool(usb_mic.get("toggle_enabled")):
            self._send_json(
                {
                    "error": usb_mic.get("detail")
                    or "USB microphone is not available in the current audio setup.",
                    "usb_mic": usb_mic,
                },
                status=409,
            )
            return
        try:
            write_usb_mic_enabled(enabled)
        except OSError as exc:
            self._send_json(
                {"error": f"write usb_mic.env failed: {exc}"},
                status=502,
            )
            return
        log_event(
            logger,
            "usb_mic.set",
            enabled=enabled,
            client=self.address_string(),
        )
        if not _schedule_usb_gadget_recompose():
            # A descriptor recompose is not a broker verb: there is no result
            # to answer, only the scheduler's own refusal.
            failed_status = aec_endpoints.aec_full_status()
            self._send_refused(
                error=(
                    "USB microphone preference was saved, but its "
                    "hardware update could not be scheduled."
                ),
                code="usb_mic_recompose_schedule_failed",
                intent_saved=True,
                requested_enabled=enabled,
                usb_mic=failed_status.get("usb_mic") or {},
            )
            return
        self._send_accepted(**aec_endpoints.aec_full_status())
        return

    def _post_aec_usb_mic_leg(self) -> None:
        """Persist the computer-mic source, then restart its producer only."""

        global _usb_mic_leg_apply_pending

        body = self._read_json()
        leg = body.get("leg")
        if not isinstance(leg, str) or not leg.strip():
            self._send_json(
                {"error": "leg must be a non-empty string"},
                status=400,
            )
            return
        leg = leg.strip()
        # Match GET /aec's fresh reconciler-owned view. jasper-control is
        # long-lived, so its process environment can lag a mic hotplug.
        choices = usb_mic_leg_choices(aec_endpoints.fresh_jasper_env())
        allowed = {
            str(choice.get("value") or "")
            for choice in choices
            if isinstance(choice, dict)
        }
        if leg not in allowed:
            self._send_json(
                {
                    "error": (
                        "leg is not available for the current microphone profile"
                    ),
                    "requested_leg": leg,
                    "choices": choices,
                },
                status=409,
            )
            return
        # Serialize the read/write/apply decision across ThreadingHTTPServer
        # workers. Same-value saves are true no-ops. A deliberate changed
        # value clears systemd's crash-loop counter before restart so rapid
        # authenticated changes cannot spend StartLimitAction=reboot's
        # recovery budget (the reconciler uses the same safety contract).
        with _usb_mic_leg_apply_lock:
            persisted_matches = read_usb_mic_leg() == leg
            if persisted_matches:
                current_status = aec_endpoints.aec_full_status()
                selection = (current_status.get("usb_mic") or {}).get(
                    "source_selection"
                ) or {}
                applied = selection.get("applied") or {}
                if applied.get("value") == leg:
                    _usb_mic_leg_apply_pending = None
                    log_event(
                        logger,
                        "usb_mic.leg_unchanged",
                        leg=leg,
                        client=self.address_string(),
                    )
                    self._send_json(current_status)
                    return
                pending = _usb_mic_leg_apply_pending
                if (
                    pending is not None
                    and pending[0] == leg
                    and time.monotonic() - pending[1]
                    < _USB_MIC_LEG_APPLY_COALESCE_SECONDS
                ):
                    log_event(
                        logger,
                        "usb_mic.leg_apply_pending",
                        leg=leg,
                        client=self.address_string(),
                    )
                    self._send_json(current_status)
                    return
            else:
                try:
                    write_usb_mic_leg(leg)
                except ValueError as exc:
                    self._send_json({"error": str(exc)}, status=400)
                    return
                except OSError as exc:
                    self._send_json(
                        {"error": f"write usb_mic.env failed: {exc}"},
                        status=502,
                    )
                    return
            log_event(
                logger,
                ("usb_mic.leg_reapply" if persisted_matches else "usb_mic.leg_set"),
                leg=leg,
                client=self.address_string(),
            )
            restart = restart_broker.reset_then_manage(
                aec_endpoints.AEC_BRIDGE_SERVICE,
                verb="restart",
                reason="usb_mic_leg",
                no_block=True,
                # jasper-web's /aec/usb-mic-leg proxy_post budgets for two
                # legs at this bound (wake_setup._AEC_BROKER_KICK_PROXY_TIMEOUT_SEC).
                timeout=_ONESHOT_KICK_TIMEOUT_SEC,
                reset_timeout=_ONESHOT_KICK_TIMEOUT_SEC,
            )
            if not restart.get("ok"):
                failed_status = aec_endpoints.aec_full_status()
                self._send_refused(
                    error=(
                        "Computer microphone source was saved, but the "
                        "microphone bridge restart could not be scheduled."
                    ),
                    code="usb_mic_leg_restart_failed",
                    intent_saved=True,
                    requested_leg=leg,
                    usb_mic=failed_status.get("usb_mic") or {},
                )
                return
            _usb_mic_leg_apply_pending = (leg, time.monotonic())
        self._send_accepted(**aec_endpoints.aec_full_status())
        return

    def _post_aec_threshold(self) -> None:
        # Sensitivity slider on the /assistant/wake/ page. Writes
        # JASPER_WAKE_THRESHOLD into wake_model.env (same
        # file the /assistant/wake/ form save writes the model into)
        # and restarts jasper-voice — the openWakeWord
        # detector reads the threshold at startup, so a hot
        # config change without a restart wouldn't take
        # effect on the next wake.
        #
        # AEC-mode and leg toggles share the reconciler
        # which already restarts voice; threshold-only
        # changes bypass the reconciler since they don't
        # need the bridge to restart. Non-blocking — the
        # slider's "Applying…" state is just UX.
        body = self._read_json()
        try:
            threshold = float(cast(Any, body.get("threshold")))
        except (TypeError, ValueError):
            self._send_json(
                {"error": "threshold must be a number"},
                status=400,
            )
            return
        if not 0.0 <= threshold <= 1.0:
            self._send_json(
                {"error": "threshold must be between 0 and 1"},
                status=400,
            )
            return
        try:
            wake_models.select_wake_threshold(threshold, via="control", client=self.address_string())
        except (OSError, ValueError) as e:
            self._send_json(
                {"error": f"write wake_model.env failed: {e}"},
                status=502,
            )
            return
        restart = restart_broker.manage_units(
            JASPER_VOICE_SERVICE,
            verb="restart",
            reason="wake_threshold",
            no_block=True,
            timeout=5.0,
        )
        if not restart.get("ok"):
            self._send_refused(
                error=(
                    "Sensitivity was saved, but the assistant restart "
                    "could not be scheduled."
                ),
                code="wake_threshold_restart_failed",
                intent_saved=True,
                threshold=threshold,
            )
            return
        self._send_accepted(threshold=threshold)
        return

    def _post_aec_commission(self) -> None:
        # One-tap chip-AEC re-commissioning: start the root oneshot that runs
        # the audible measurement (minutes; stops voice/AEC while it runs).
        # Button-initiated only — nothing else starts this unit. Token-gated
        # like the other high-impact /aec mutations. The lock makes
        # check-then-start atomic across worker threads.
        with _aec_commission_start_lock:
            if _aec_commission_running():
                self._send_json(
                    {
                        "error": "chip-AEC re-commissioning is already running",
                        "commission": _commission_start_body(running=True),
                    },
                    status=409,
                )
                return
            started = _start_aec_commission()
        if not started:
            self._send_refused(
                error="the re-commissioning run could not be started",
                code="aec_commission_start_failed",
                commission=_commission_start_body(running=False),
            )
            return
        log_event(
            logger,
            "aec.commission.start",
            client=self.address_string(),
        )
        self._send_accepted(**aec_endpoints.aec_full_status())
        return

    def _post_aec_firmware_update(self) -> None:
        status = aec_endpoints.aec_full_status()
        firmware = status.get("firmware_update")
        action = firmware.get("action") if isinstance(firmware, dict) else {}
        if not isinstance(action, dict) or not action.get("enabled"):
            detail = (
                firmware.get("detail")
                if isinstance(firmware, dict)
                else "microphone firmware update is not available"
            )
            self._send_json({"error": detail}, status=409)
            return
        try:
            _start_xvf_firmware_update()
        except (OSError, subprocess.SubprocessError) as e:
            self._send_json(
                {"error": f"firmware update start failed: {e}"},
                status=502,
            )
            return
        log_event(
            logger,
            "aec.firmware_update.start",
            client=self.address_string(),
            target=(firmware.get("target") or {}).get("id")
            if isinstance(firmware, dict)
            else "",
        )
        self._send_accepted(**aec_endpoints.aec_full_status())
        return
