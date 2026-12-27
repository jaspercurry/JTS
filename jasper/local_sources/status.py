# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Single owner of local-source availability, enabled and effective status.

``read_source_status()`` is a wire format: the exact JSON body of the
``/sources/`` wizard's ``GET /state``. jasper-control's mux status reads
``available`` and ``enabled`` from it.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any, Mapping

from ..output.usb_port_role import gadget_unavailable_detail
from jasper.local_sources.bluetooth_availability import (
    BluetoothAvailability,
    probe_bluetooth_availability,
)
from ..fanin.status import (
    DIRECT_HEALTH_CAPTURING,
    DIRECT_HEALTH_IDLE,
    extract_direct_sample,
    read_fanin_status,
)
from jasper.local_sources.music_sources import SOURCE_SPECS, Source
from jasper.output.classify import current_usb_data_role
from jasper.platform.install_remedy import INSTALL_AGAIN
from jasper.platform.service_units import read_unit_states, unit_active, unit_activating, unit_loaded
from jasper.platform.source_intent_units import BLUETOOTH_SERVICE
from jasper.local_sources.source_intent import read_source_intents
from jasper.output.usbgadget import uac2_card_present
from ..grouping.config import LOCAL_SOURCES_PARK_REASON_BONDED_FOLLOWER
from .markers import local_sources_allowed
from .registry import local_source_lifecycle

logger = logging.getLogger(__name__)

_BLUETOOTH_STATE_TIMEOUT_SEC = 5.0


def _intent_unit(source: Source) -> str:
    unit = local_source_lifecycle(source).intent_unit
    if unit is None:
        raise RuntimeError(f"{source.value} has no systemd intent unit")
    return unit


def _single_unit(units: tuple[str, ...], label: str) -> str:
    if len(units) != 1:
        raise RuntimeError(f"{label} expected one unit, got {units!r}")
    return units[0]


# The derived USB lifecycle unit; jasper.local_sources.source_intent owns the
# intent. The composite gadget unit owns the host-visible ConfigFS gadget (USB
# network plus user-toggled audio).
USBSINK_UNIT = _intent_unit(Source.USBSINK)
USBSINK_GADGET_UNIT = _single_unit(
    local_source_lifecycle(Source.USBSINK).advertise_units,
    "USB Audio Input advertise units",
)
# read_unit_states() returning None means systemctl itself is unreachable, timed
# out or answered nothing, not that no JTS units are installed. Every source then
# reports this and not that it is missing, so the UI suggests a retry and not a new
# install on a speaker that is fine.
CHECK_FAILED_REASON = (
    "The speaker could not check this source right now. Try again in a moment."
)
# What the pages say for a source change that failed. The log names the cause.
CHANGE_FAILED_REASON = (
    "The speaker could not finish this change. Try again in a moment. If that does "
    "not help, press Reboot speaker on the Status page."
)

BLUETOOTH_RUNTIME_UNITS = local_source_lifecycle(Source.BLUETOOTH).runtime_units
_BLUETOOTH_LIFECYCLE = local_source_lifecycle(Source.BLUETOOTH)
_STATE_UNITS = tuple(dict.fromkeys((
    *local_source_lifecycle(Source.AIRPLAY).runtime_units,
    *local_source_lifecycle(Source.SPOTIFY).runtime_units,
    USBSINK_UNIT,
    USBSINK_GADGET_UNIT,
    BLUETOOTH_SERVICE,
    *_BLUETOOTH_LIFECYCLE.runtime_units,
)))


def _usbsink_capability() -> tuple[bool, str]:
    try:
        state = current_usb_data_role()
    except (OSError, RuntimeError, ValueError) as exc:
        logger.debug("USB data-role probe failed: %s", exc)
        return False, CHECK_FAILED_REASON
    return state.gadget_available, gadget_unavailable_detail(state)


def _source_state(
    source: Source,
    *,
    desired: bool,
    observed: bool,
    available: bool,
    parked: bool = False,
    unavailable_reason: str = "",
    degraded_reason: str = "",
) -> dict[str, bool | str]:
    if parked:
        effective = "parked"
    elif desired and not available:
        effective = "unavailable"
    elif observed != desired:
        effective = "degraded"
    else:
        effective = "on" if observed else "off"
    state: dict[str, bool | str] = {
        # The persisted choice, never an inference from a process that may have
        # crashed.
        "enabled": bool(desired),
        "effective": effective,
        "available": bool(available),
    }
    if not available and unavailable_reason:
        state["unavailableReason"] = unavailable_reason
    if effective == "degraded":
        # `jasper-doctor` names the cause for an operator.
        state["degradedReason"] = degraded_reason or SOURCE_SPECS[source].display_name + (
            " is on, but it does not work right now. If this stays, turn it off and "
            "on again, or press Reboot speaker on the Status page." if desired else
            " is off, but it still runs. If this stays, press Reboot speaker on the "
            "Status page."
        )
    return state


def _source_availability(
    source: Source,
    *,
    records: Mapping[str, dict[str, Any]] | None,
    bluetooth: BluetoothAvailability | None = None,
) -> tuple[bool, str]:
    """Whether ``source`` may run now, and the reason it may not ("" when it may).

    Precedence: the unit-state read itself (``records`` is None when systemctl was
    unreachable, which is not "not installed"), then the source's units, then
    hardware (USB data role; Bluetooth adapter and units together).
    """
    not_installed = (
        f"{SOURCE_SPECS[source].display_name} is not installed on this speaker. "
        f"{INSTALL_AGAIN}."
    )
    if records is None:
        return False, CHECK_FAILED_REASON
    if source == Source.BLUETOOTH:
        if bluetooth is None:
            bluetooth = _bluetooth_availability(records)
        if bluetooth.available:
            return True, ""
        if not bluetooth.radio_present:
            return False, "No Bluetooth adapter was detected on this device."
        if bluetooth.hard_blocked:
            return False, "Bluetooth is disabled by the device's hardware radio switch."
        return False, not_installed
    if source == Source.USBSINK:
        if not all(unit_loaded(records.get(unit)) for unit in (USBSINK_UNIT, USBSINK_GADGET_UNIT)):
            return False, not_installed
        gadget_available, reason = _usbsink_capability()
        return gadget_available, ("" if gadget_available else reason)
    lifecycle = local_source_lifecycle(source)
    if not all(unit_loaded(records.get(unit)) for unit in lifecycle.runtime_units):
        return False, not_installed
    return True, ""


def _systemd_source_state(
    source: Source,
    *,
    desired: bool,
    parked: bool,
    records: Mapping[str, dict[str, Any]] | None,
) -> dict[str, bool | str]:
    lifecycle = local_source_lifecycle(source)
    available, unavailable_reason = _source_availability(source, records=records)
    # With ``records`` None every unit reads as "not observed active": unknown,
    # never a fabricated "still active" degradation.
    records_map = records or {}
    active = [unit_active(records_map.get(unit)) for unit in lifecycle.runtime_units]
    return _source_state(
        source,
        desired=desired,
        observed=all(active) if desired else any(active),
        available=available,
        parked=parked,
        unavailable_reason=unavailable_reason,
    )


async def _bt_state() -> tuple[bool | None, bool]:
    """Return (powered, has_paired_hid) from the BlueZ control plane; powered is
    None when BlueZ cannot be read.

    ``has_paired_hid``: a wireless remote is paired. The wizard confirms before
    Bluetooth goes off, so the toggle doesn't silently kill the remote."""
    try:
        # Both lazy: dbus-next costs ~11 MB RSS, and jasper-control imports this
        # module at startup; only a Bluetooth probe should pay for it. Inside
        # the guard so a broken dbus-next reads as unknown like a wedged BlueZ.
        from ..bluetooth.adapter import has_paired_hid  # lazy: import cost
        from ..bluetooth.adapter import state as _bt_adapter_state  # lazy: import cost

        s = await _bt_adapter_state()
        powered = bool(s.get("powered", False))
        hid = False
        try:
            hid = await has_paired_hid()
        except Exception as e:  # noqa: BLE001
            # Non-fatal: the powered toggle still works, only the warning is lost.
            logger.debug("has_paired_hid probe failed: %s", e)
        return powered, hid
    except Exception as e:  # noqa: BLE001
        # A stopped or wedged control plane is unknown, not proof that the
        # hardware is absent.
        logger.debug("bluetooth state probe failed: %s", e)
        return None, False


def _bluetooth_units() -> tuple[str, ...]:
    lifecycle = local_source_lifecycle(Source.BLUETOOTH)
    return (BLUETOOTH_SERVICE, *lifecycle.runtime_units)


def _bluetooth_availability(
    records: Mapping[str, dict[str, Any]],
) -> BluetoothAvailability:
    return probe_bluetooth_availability(lambda unit: unit_loaded(records.get(unit)))


def bonded_follower_park_reason() -> str:
    """The bounded reason local sources (and Bluetooth) are parked, "" when not.

    ``"bonded_follower"``, or ``"role_transition_in_progress"`` for every other
    reason, so no client sees the reconciler's internal vocabulary.
    """
    allowed, reason = local_sources_allowed()
    if allowed:
        return ""
    if reason == LOCAL_SOURCES_PARK_REASON_BONDED_FOLLOWER:
        return reason
    return "role_transition_in_progress"


def bluetooth_state(
    *,
    desired: bool,
    powered: bool | None,
    records: Mapping[str, dict[str, Any]] | None,
    parked: bool,
) -> dict[str, bool | str]:
    """The one Bluetooth verdict, a ``/sources/`` state row.

    ``powered`` is None when BlueZ cannot be read; ``records`` is a
    ``read_unit_states`` batch over ``_bluetooth_units()``.
    """
    records_map = records or {}
    availability = _bluetooth_availability(records_map)
    available, unavailable_reason = _source_availability(
        Source.BLUETOOTH, records=records, bluetooth=availability,
    )
    active = [unit_active(records_map.get(unit)) for unit in BLUETOOTH_RUNTIME_UNITS]
    mismatch = powered is (not desired) or (
        not all(active) or availability.any_soft_blocked is True if desired
        else any(active) or availability.all_soft_blocked is False
    )
    # An absent adapter already explains an unreadable BlueZ.
    unread = bool(availability.error) or powered is None and availability.radio_present
    return _source_state(
        Source.BLUETOOTH,
        desired=desired,
        observed=not desired if mismatch or unread else desired,
        available=available,
        parked=parked,
        unavailable_reason=unavailable_reason,
        degraded_reason="" if mismatch else CHECK_FAILED_REASON,
    )


def sources_parked() -> bool:
    """True while the role verdict parks local sources: an active bonded follower,
    or a role transition still in flight. A config read failure honours a prior
    reconciler deny."""
    return not local_sources_allowed()[0]


def read_source_status() -> dict[str, dict[str, bool | str]]:
    """One-shot snapshot of all four sources. asyncio only for Bluetooth, whose
    dbus-next is async-only."""
    intents = read_source_intents()
    # None (not {}) means the batch itself was unavailable, which every source must
    # report as CHECK_FAILED_REASON, not as "every unit not-found".
    # ``records_map`` is only for reads of observed state.
    records = read_unit_states(_STATE_UNITS, timeout=5.0)
    records_map = records or {}
    try:
        bt_powered, bt_has_hid = asyncio.run(asyncio.wait_for(
            _bt_state(),
            timeout=_BLUETOOTH_STATE_TIMEOUT_SEC,
        ))
    except asyncio.TimeoutError:
        logger.warning(
            "Bluetooth state probe exceeded %.1fs",
            _BLUETOOTH_STATE_TIMEOUT_SEC,
        )
        bt_powered, bt_has_hid = None, False
    parked = sources_parked()
    usbsink_available, usbsink_reason = _source_availability(
        Source.USBSINK, records=records,
    )
    usbsink_main_active = unit_active(records_map.get(USBSINK_UNIT))
    # Host-visible audio is the uac2 ALSA card, NOT gadget-unit activity: the
    # composite gadget also carries the USB management network and outlives audio.
    usbsink_card_present = uac2_card_present()
    usbsink_starting = unit_activating(records_map.get(USBSINK_UNIT))
    fanin_status = read_fanin_status()
    usbsink_direct_sample = extract_direct_sample(fanin_status)
    usbsink_direct_present = usbsink_direct_sample is not None
    usbsink_direct_healthy = (
        usbsink_direct_sample is not None
        and usbsink_direct_sample.present
        and usbsink_direct_sample.health
        in {DIRECT_HEALTH_IDLE, DIRECT_HEALTH_CAPTURING}
    )
    usbsink_desired = intents[Source.USBSINK]
    # jasper-usbsink is a process-free readiness marker; fan-in is the real PCM
    # consumer. Desired-On therefore requires all three boundaries; Desired-Off
    # treats any surviving one as drift.
    usbsink_effectively_on = (
        (usbsink_main_active or usbsink_starting)
        and usbsink_card_present
        and usbsink_direct_healthy
        if usbsink_desired
        else (
            usbsink_main_active
            or usbsink_starting
            or usbsink_card_present
            or usbsink_direct_present
        )
    )
    bt_state = bluetooth_state(
        desired=intents[Source.BLUETOOTH],
        powered=bt_powered,
        records=records,
        parked=parked,
    )
    return {
        # Not a source: the page iterates a fixed SOURCES list. It disables the
        # toggles while parked, and POST /set answers 409.
        "pair": {"parked": parked},
        "airplay": _systemd_source_state(
            Source.AIRPLAY,
            desired=intents[Source.AIRPLAY], parked=parked,
            records=records,
        ),
        "bluetooth": {**bt_state, "hasPairedHid": bt_has_hid},
        "spotify": _systemd_source_state(
            Source.SPOTIFY,
            desired=intents[Source.SPOTIFY], parked=parked,
            records=records,
        ),
        "usbsink": _source_state(
            Source.USBSINK,
            desired=usbsink_desired,
            observed=usbsink_effectively_on,
            available=usbsink_available,
            parked=parked,
            unavailable_reason=usbsink_reason,
        ),
    }


def enable_blocker(source: Source) -> str:
    """Return "" when ``source`` may be turned on now, else the reason."""
    units = (
        _bluetooth_units() if source == Source.BLUETOOTH
        else local_source_lifecycle(source).runtime_units
    )
    available, reason = _source_availability(
        source, records=read_unit_states(units, timeout=5.0),
    )
    return "" if available else reason


__all__ = [
    "bluetooth_state",
    "bonded_follower_park_reason",
    "enable_blocker",
    "read_source_status",
    "sources_parked",
]
