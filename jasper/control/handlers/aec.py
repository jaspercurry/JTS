# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""HTTP routes for the aec control-plane concern."""

from __future__ import annotations

import logging
import threading
import time
from typing import Any

from jasper.platform.http_json import JsonAnswer, Refused
from jasper.platform.log_event import log_event
from jasper.platform.service_units import AEC_BRIDGE_SERVICE
from jasper.usbsink.usb_mic import (
    read_usb_mic_leg,
    usb_mic_leg_choices,
    write_usb_mic_enabled,
    write_usb_mic_leg,
)
from .. import aec_endpoints
from jasper.platform import restart_broker
from ._base import ControlHandlerMixin, accepted, logger


_USB_MIC_APPLY_UNIT = "jasper-usbmic-apply.service"
_maintenance_logger = logging.getLogger(aec_endpoints.__name__)
# A `--no-block` systemctl call returns in ms, so this bounds only a stuck
# broker. A kick can spend it twice (reset-failed, then the verb), each time plus
# source_intent_units._CLIENT_SOCKET_MARGIN_SEC: 14 s, inside nginx's 60 s.
_ONESHOT_KICK_TIMEOUT_SEC = 2.0


def _scheduled(
    resp: dict[str, Any],
    unit: str,
    *,
    event_prefix: str,
    extra_fields: dict[str, Any] | None = None,
) -> bool:
    """Whether the broker queued the kick; a rejected reset (#3237) does not count."""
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
    """Hand the delayed apply to systemd before returning to the client.

    Restarting a running oneshot cancels its 350 ms grace sleep and begins it
    again, so rapid switch changes debounce. Unlike an in-process Timer, the job
    survives jasper-control exiting after this request.
    """
    resp = restart_broker.reset_then_manage(
        _USB_MIC_APPLY_UNIT,
        verb="restart",
        reason="usb_mic_recompose",
        timeout=_ONESHOT_KICK_TIMEOUT_SEC,
        reset_timeout=_ONESHOT_KICK_TIMEOUT_SEC,
    )
    return _scheduled(
        resp, _USB_MIC_APPLY_UNIT, event_prefix="usb_mic.recompose",
        extra_fields={"grace_ms": 350, "max_attempts": 4},
    )


def _aec_commission_running() -> bool:
    return aec_endpoints.unit_active(aec_endpoints.AEC_COMMISSION_SERVICE)


def _start_aec_commission() -> bool:
    """Queue the audible re-commissioning run; it takes minutes, and the /aec
    poll's ``commission.running`` tracks it. No ``reset-failed`` first: the
    broker denies that verb for a START_ONLY unit.
    """
    unit = aec_endpoints.AEC_COMMISSION_SERVICE
    resp = restart_broker.manage_units(
        unit, verb="start", reason="aec_commission_start",
        timeout=_ONESHOT_KICK_TIMEOUT_SEC,
    )
    return _scheduled(resp, unit, event_prefix="aec_commission.start")


def _start_xvf_firmware_update() -> bool:
    unit = aec_endpoints.XVF_FIRMWARE_UPDATE_SERVICE
    resp = restart_broker.manage_units(
        unit, verb="start", reason="xvf_firmware_update",
        timeout=_ONESHOT_KICK_TIMEOUT_SEC,
    )
    return _scheduled(resp, unit, event_prefix="xvf_firmware_update.start")


_USB_MIC_LEG_APPLY_COALESCE_SECONDS = 5.0
_usb_mic_leg_apply_lock = threading.Lock()
_usb_mic_leg_apply_pending: tuple[str, float] | None = None
# Makes POST /aec/commission's check-then-start atomic across worker threads.
_aec_commission_start_lock = threading.Lock()


def _commission_start_body(*, running: bool) -> dict[str, Any]:
    """The `commission` object on a start refusal, with GET /aec's keys."""
    return {"running": running, "state": "", "detail": ""}


class AecRoutes(ControlHandlerMixin):
    def _get_aec(self) -> JsonAnswer:
        return aec_endpoints.aec_full_status()

    def _post_aec_usb_mic(self) -> JsonAnswer:
        # The gadget restart is slightly delayed, so a request that arrives over
        # its own USB-NCM link gets this response before re-enumeration drops
        # that link for a few seconds.
        body = self._read_json()
        enabled = body.get("enabled")
        if not isinstance(enabled, bool):
            raise Refused("enabled must be a boolean")
        current = aec_endpoints.aec_full_status()
        usb_mic = current.get("usb_mic") or {}
        if enabled and not bool(usb_mic.get("toggle_enabled")):
            raise Refused(
                usb_mic.get("detail")
                or "USB microphone is not available in the current audio setup.",
                409, usb_mic=usb_mic,
            )
        try:
            write_usb_mic_enabled(enabled)
        except OSError as exc:
            raise Refused(f"write usb_mic.env failed: {exc}", 502) from exc
        log_event(
            logger,
            "usb_mic.set",
            enabled=enabled,
            client=self.address_string(),
        )
        if not _schedule_usb_gadget_recompose():
            # A descriptor recompose is not a broker verb: there is no result
            # to answer, only the scheduler's own refusal.
            raise Refused(
                "USB microphone preference was saved, but its "
                "hardware update could not be scheduled.",
                502, "usb_mic_recompose_schedule_failed",
                intent_saved=True,
                requested_enabled=enabled,
                usb_mic=aec_endpoints.aec_full_status().get("usb_mic") or {},
            )
        return accepted(**aec_endpoints.aec_full_status())

    def _post_aec_usb_mic_leg(self) -> JsonAnswer:
        """Persist the computer-mic source, then restart its producer only."""

        global _usb_mic_leg_apply_pending

        body = self._read_json()
        leg = body.get("leg")
        if not isinstance(leg, str) or not leg.strip():
            raise Refused("leg must be a non-empty string")
        leg = leg.strip()
        # The file, not os.environ: this process's environment can lag a mic
        # hotplug.
        choices = usb_mic_leg_choices(aec_endpoints.fresh_jasper_env())
        allowed = {
            str(choice.get("value") or "")
            for choice in choices
            if isinstance(choice, dict)
        }
        if leg not in allowed:
            raise Refused(
                "leg is not available for the current microphone profile", 409,
                requested_leg=leg, choices=choices,
            )
        # Under the lock, a same-value save is a no-op. A changed value clears
        # systemd's crash-loop counter before the restart, so rapid changes
        # cannot spend the restart burst.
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
                    return current_status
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
                    return current_status
            else:
                try:
                    write_usb_mic_leg(leg)
                except ValueError as exc:
                    raise Refused(str(exc)) from exc
                except OSError as exc:
                    raise Refused(f"write usb_mic.env failed: {exc}", 502) from exc
            log_event(
                logger,
                ("usb_mic.leg_reapply" if persisted_matches else "usb_mic.leg_set"),
                leg=leg,
                client=self.address_string(),
            )
            restart = restart_broker.reset_then_manage(
                AEC_BRIDGE_SERVICE,
                verb="restart",
                reason="usb_mic_leg",
                no_block=True,
                timeout=_ONESHOT_KICK_TIMEOUT_SEC,
                reset_timeout=_ONESHOT_KICK_TIMEOUT_SEC,
            )
            if not restart.get("ok"):
                raise Refused(
                    "Computer microphone source was saved, but the "
                    "microphone bridge restart could not be scheduled.",
                    502, "usb_mic_leg_restart_failed",
                    intent_saved=True,
                    requested_leg=leg,
                    usb_mic=aec_endpoints.aec_full_status().get("usb_mic") or {},
                )
            _usb_mic_leg_apply_pending = (leg, time.monotonic())
        return accepted(**aec_endpoints.aec_full_status())

    def _post_aec_commission(self) -> JsonAnswer:
        # Audible, takes minutes, and stops voice/AEC while it runs, so only a
        # button may start it.
        with _aec_commission_start_lock:
            if _aec_commission_running():
                raise Refused(
                    "chip-AEC re-commissioning is already running", 409,
                    commission=_commission_start_body(running=True),
                )
            started = _start_aec_commission()
        if not started:
            raise Refused(
                "the re-commissioning run could not be started",
                502, "aec_commission_start_failed",
                commission=_commission_start_body(running=False),
            )
        log_event(
            logger,
            "aec.commission.start",
            client=self.address_string(),
        )
        return accepted(**aec_endpoints.aec_full_status())

    def _post_aec_firmware_update(self) -> JsonAnswer:
        status = aec_endpoints.aec_full_status()
        firmware = status.get("firmware_update")
        action = firmware.get("action") if isinstance(firmware, dict) else {}
        if not isinstance(action, dict) or not action.get("enabled"):
            raise Refused(
                str(firmware.get("detail")) if isinstance(firmware, dict)
                else "microphone firmware update is not available",
                409,
            )
        if not _start_xvf_firmware_update():
            raise Refused(
                "the microphone firmware update could not be started",
                502, "firmware_update_start_failed",
            )
        log_event(
            logger,
            "aec.firmware_update.start",
            client=self.address_string(),
            target=(firmware.get("target") or {}).get("id")
            if isinstance(firmware, dict)
            else "",
        )
        return accepted(**aec_endpoints.aec_full_status())
