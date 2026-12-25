# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Source and coupling unit names and timeout budgets.

A near-stdlib leaf, so clients need not load root host operations from
``jasper.local_sources.reconcile``.
"""

from __future__ import annotations

from jasper.platform.service_units import (
    AUDIO_HARDWARE_RECONCILE_UNIT,
    FANIN_SERVICE,
    LIBRESPOT_SERVICE,
    SHAIRPORT_SYNC_SERVICE,
    USBGADGET_SERVICE,
)

RECONCILE_UNIT = "jasper-source-intent-reconcile.service"

_RESET_FAILED_ACTION_TIMEOUT_SEC = 5.0
USB_DIRECT_SETTLE_ATTEMPTS = 20
USB_DIRECT_SETTLE_SECONDS = 0.25
USB_DIRECT_PROBE_TIMEOUT_SEC = 1.0

BLUETOOTH_SERVICE = "bluetooth.service"
_ACCESSORY_RECONCILE_UNIT = "jasper-accessory-reconcile.service"
USB_COUPLING_UNIT = "jasper-fanin-coupling-auto.service"
# A blocking source-unit action has two finite layers: the unit's explicit
# TimeoutStartSec/TimeoutStopSec, then this client's slightly longer subprocess bound,
# so a client never reports timeout while PID 1 may still legally run the job.
# ``restart`` can consume both service ceilings. USB may spend 30 s in its wait-card
# ExecStartPre.
_DEFAULT_UNIT_ACTION_TIMEOUT_SEC = 15.0
_UNIT_ENABLEMENT_ACTION_TIMEOUT_SEC = 5.0
# These run with `--no-reload`: on systemd 257 `systemctl is-enabled` and
# `UnitFileState` read the change back immediately, and the implicit daemon-reload cost
# 3.6-14.9 s per call under memory pressure. Removal condition: a caller here writes a
# unit file.
UNIT_ENABLEMENT_VERBS = frozenset({"enable", "disable"})
UNIT_STATE_QUERY_TIMEOUT_SEC = 2.0
_UNIT_ACTION_CLIENT_MARGIN_SEC = 1.0
_SOURCE_UNIT_SYSTEMD_TIMEOUT_SEC: dict[str, tuple[float, float]] = {
    # unit: (TimeoutStartSec, TimeoutStopSec)
    SHAIRPORT_SYNC_SERVICE: (30.0, 5.0),
    "nqptp.service": (2.0, 5.0),
    LIBRESPOT_SERVICE: (2.0, 5.0),
    "bluealsa.service": (5.0, 5.0),
    "bluealsa-aplay.service": (2.0, 5.0),
    "bt-agent.service": (2.0, 10.0),
    USBGADGET_SERVICE: (5.0, 5.0),
    "jasper-usbsink.service": (40.0, 5.0),
}
_CONTROL_UNIT_SYSTEMD_TIMEOUT_SEC: dict[str, tuple[float, float]] = {
    BLUETOOTH_SERVICE: (10.0, 10.0),
}
# A unit's declared TimeoutStartSec is not always the bound on the whole start phase.
# Measured across 13 gadget starts on one boot (systemd 257): every one ran past the
# declared TimeoutStartSec=5s without being terminated (6.48 s to 25.51 s), with no
# drop-in. systemd.service(5) does not state how it applies to a Type=oneshot with
# several Exec* commands, so model one declared ceiling per command, the conservative
# reading. Units absent here keep their declared ceiling: only the gadget's phases have
# been measured.
_UNIT_PHASE_COMMAND_COUNTS: dict[str, tuple[int, int]] = {
    # unit: (start-phase Exec* commands, stop-phase Exec* commands)
    # ExecCondition + 2 ExecStartPre + ExecStart + ExecStartPost; 2 ExecStop +
    # 5 ExecStopPost.
    USBGADGET_SERVICE: (5, 7),
}
# Manager default for dependencies without a TimeoutStartSec override.
_SYSTEMD_DEFAULT_TIMEOUT_START_SEC = 90.0
_FANIN_RESTART_BACKOFF_SEC = 5.0
# What PID 1 can legally wait on before the gadget's own start phase begins: the units
# jasper-usbgadget.service pulls and orders After=. jasper-audio-hardware-reconcile is a
# Type=oneshot without RemainAfterExit, so every gadget start re-queues it. jasper-fanin
# declares no start override and so takes the manager default, plus its RestartSec when
# in restart backoff. Summed, though the three normally start concurrently: a ceiling,
# not an expected wait.
_USB_GADGET_START_DEPENDENCY_SEC: dict[str, float] = {
    "jasper-usb-network-plan.service": 10.0,
    AUDIO_HARDWARE_RECONCILE_UNIT: 50.0,
    FANIN_SERVICE: (_SYSTEMD_DEFAULT_TIMEOUT_START_SEC + _FANIN_RESTART_BACKOFF_SEC),
}
# A synchronous start waits for the whole required dependency transaction. AirPlay's
# unit Requires=/After= nqptp, so a cold start legally consumes both start ceilings.
_SOURCE_UNIT_START_DEPENDENCY_TIMEOUT_SEC: dict[str, float] = {
    SHAIRPORT_SYNC_SERVICE: _SOURCE_UNIT_SYSTEMD_TIMEOUT_SEC["nqptp.service"][0],
    USBGADGET_SERVICE: sum(_USB_GADGET_START_DEPENDENCY_SEC.values()),
}
# `reset-failed` has no unit transition to wait on, so
# :func:`~jasper.platform.restart_broker.reset_then_manage` bounds it independently.
_RESET_TIMEOUT_SEC = 5.0

_CLIENT_SOCKET_MARGIN_SEC = 5.0  # client waits this much past the exec bound


def operation_ceiling_sec(timeout: float, *, reset_failed: bool) -> float:
    """Seconds one broker op can take. Each broker leg pays the socket margin."""
    preamble = _RESET_TIMEOUT_SEC + _CLIENT_SOCKET_MARGIN_SEC if reset_failed else 0.0
    return preamble + timeout + _CLIENT_SOCKET_MARGIN_SEC


# Bound on ``jasper.control.fanin_converge``'s blocking start of the audio-hardware
# reconciler. A timeout costs only a delayed marker re-derivation, which the next
# udev/boot/deploy event converges anyway.
_HARDWARE_RECONCILE_TIMEOUT_SEC = 15.0


# --- The ceiling one `--auto` pass needs -------------------------------------
#
# TimeoutStartSec of ``jasper-fanin-coupling-auto.service`` must outlast the blocking work
# of :func:`~jasper.route.coupling.reconcile_auto`, enumerated for a live broker. As root,
# ``restart_broker.manage_units`` repeats a call directly on ``BrokerUnavailable``; that
# time comes out of the headroom below.

# Entry-lock wait (10 s), convergence gate/graph/applied-record reads (4 s), the baseline
# re-emit (25 s, an unmeasured allowance for its imports, compile and proof on a Pi Zero
# 2 W), and two :data:`~jasper.platform.atomic_io.ENV_FILE_LOCK_TIMEOUT_SECONDS` waits
# (10 s each: the combo write and the fanin write).
_COUPLING_AUTO_NON_DAEMON_WORK_SEC = 59.0
COUPLING_AUTO_ENUMERATED_WORST_SEC = (
    _COUPLING_AUTO_NON_DAEMON_WORK_SEC
    + operation_ceiling_sec(_HARDWARE_RECONCILE_TIMEOUT_SEC, reset_failed=False)
    # ``reconcile_coupling`` restarts outputd and fan-in; when its fan-in restart
    # fails, the USB combo asks for one more.
    + 3 * operation_ceiling_sec(8.0, reset_failed=True)
)
# :func:`~jasper.route.coupling._reconcile_camilla` has NO timeout of its own, so no finite
# ceiling covers the pass and this headroom is a courtesy. Removal condition: that call
# carries its own bound.
_COUPLING_AUTO_CEILING_HEADROOM_SEC = 270.0
COUPLING_AUTO_TIMEOUT_START_SEC = (
    COUPLING_AUTO_ENUMERATED_WORST_SEC + _COUPLING_AUTO_CEILING_HEADROOM_SEC
)

# A synchronous ``systemctl start`` of an owner oneshot may wait for its full activation.
# Bluetooth does not start the accessory owner (it publishes a request file), so that entry
# and the two accessory barriers below are unspent headroom. The 5-second margin is
# broker/client overhead.
_OWNER_UNIT_ACTION_TIMEOUT_SEC = {
    _ACCESSORY_RECONCILE_UNIT: 65.0,  # target TimeoutStartSec=60
    USB_COUPLING_UNIT: operation_ceiling_sec(
        COUPLING_AUTO_TIMEOUT_START_SEC, reset_failed=False
    ),
}


def unit_action_timeout_sec(unit: str, verb: str) -> float:
    if verb == "start" and unit in _OWNER_UNIT_ACTION_TIMEOUT_SEC:
        return _OWNER_UNIT_ACTION_TIMEOUT_SEC[unit]
    if verb in UNIT_ENABLEMENT_VERBS:
        return _UNIT_ENABLEMENT_ACTION_TIMEOUT_SEC
    if verb == "reset-failed":
        return _RESET_FAILED_ACTION_TIMEOUT_SEC
    bounds = _SOURCE_UNIT_SYSTEMD_TIMEOUT_SEC.get(
        unit
    ) or _CONTROL_UNIT_SYSTEMD_TIMEOUT_SEC.get(unit)
    if bounds is None or verb not in {"start", "stop", "restart"}:
        return _DEFAULT_UNIT_ACTION_TIMEOUT_SEC
    declared_start, declared_stop = bounds
    start_commands, stop_commands = _UNIT_PHASE_COMMAND_COUNTS.get(unit, (1, 1))
    start_timeout = declared_start * start_commands
    stop_timeout = declared_stop * stop_commands
    dependency_timeout = _SOURCE_UNIT_START_DEPENDENCY_TIMEOUT_SEC.get(unit, 0.0)
    service_timeout = {
        "start": start_timeout + dependency_timeout,
        "stop": stop_timeout,
        "restart": start_timeout + stop_timeout + dependency_timeout,
    }[verb]
    return service_timeout + _UNIT_ACTION_CLIENT_MARGIN_SEC


# A maximally cold On pass blocks once on each of these; the gadget recompose also waits for
# its dependencies. The outer budget below adds every enablement pre/action/post sequence, the
# state probes, the owner barriers, bounded BlueZ/RF-kill work, direct-lane settling, and
# the failed-USB rollback.
_WORST_CASE_ORDINARY_START_ACTIONS = (
    (SHAIRPORT_SYNC_SERVICE, "start"),
    (LIBRESPOT_SERVICE, "start"),
    (BLUETOOTH_SERVICE, "start"),
    ("bluealsa.service", "start"),
    ("bluealsa-aplay.service", "start"),
    ("bt-agent.service", "start"),
    (USBGADGET_SERVICE, "restart"),
    ("jasper-usbsink.service", "start"),
)
_NON_SYSTEMD_RECONCILE_BUDGET_SEC = 15.0
_MAX_ENABLEMENT_TRANSITIONS = 7
_MAX_ENSURE_ACTIVE_TRANSITIONS = len(_WORST_CASE_ORDINARY_START_ACTIONS)
# Ordinary/Bluetooth appliers converge every runtime unit; USB converges only its intent
# unit, because the gadget is an ordered dependency. Frozen rather than computed, so this
# leaf does not import jasper.local_sources; tests/test_source_intent_systemd.py compares it
# with the registry.
_MAX_FAILED_RESET_TRANSITIONS = 7
_ENABLEMENT_TRANSITION_BUDGET_SEC = (
    2 * UNIT_STATE_QUERY_TIMEOUT_SEC + _UNIT_ENABLEMENT_ACTION_TIMEOUT_SEC
)
_FAILED_RESET_BUDGET_SEC = _MAX_FAILED_RESET_TRANSITIONS * (
    2 * UNIT_STATE_QUERY_TIMEOUT_SEC
    + unit_action_timeout_sec("source.service", "reset-failed")
)
_ACTIVE_TRANSITION_BUDGET_SEC = sum(
    unit_action_timeout_sec(unit, verb)
    for unit, verb in _WORST_CASE_ORDINARY_START_ACTIONS
) + (2 * UNIT_STATE_QUERY_TIMEOUT_SEC * _MAX_ENSURE_ACTIVE_TRANSITIONS)
_OWNER_RECONCILE_BUDGET_SEC = (
    2 * _OWNER_UNIT_ACTION_TIMEOUT_SEC[_ACCESSORY_RECONCILE_UNIT]
    + _OWNER_UNIT_ACTION_TIMEOUT_SEC[USB_COUPLING_UNIT]
)
_BLUETOOTH_CONTROL_BUDGET_SEC = 30.0
_USB_DIRECT_WAIT_BUDGET_SEC = (
    USB_DIRECT_SETTLE_ATTEMPTS * USB_DIRECT_PROBE_TIMEOUT_SEC
    + (USB_DIRECT_SETTLE_ATTEMPTS - 1) * USB_DIRECT_SETTLE_SECONDS
)
# The failed-On rollback, in the call order of the USB applier's except-branch: stop the
# derived unit (an active probe either side of the stop, then one failed-state reset
# sequence), disable it (an enablement probe either side), recompose the gadget to NCM-only,
# stop the gadget when audio survived that, and start the coupling owner to disarm the
# direct lane. The non-systemd budget carries the live-state probes between those steps.
_USB_FAILED_ON_CLEANUP_BUDGET_SEC = (
    2 * UNIT_STATE_QUERY_TIMEOUT_SEC
    + unit_action_timeout_sec("jasper-usbsink.service", "stop")
    + (2 * UNIT_STATE_QUERY_TIMEOUT_SEC + _RESET_FAILED_ACTION_TIMEOUT_SEC)
    + _ENABLEMENT_TRANSITION_BUDGET_SEC
    + unit_action_timeout_sec(USBGADGET_SERVICE, "restart")
    + unit_action_timeout_sec(USBGADGET_SERVICE, "stop")
    + _OWNER_UNIT_ACTION_TIMEOUT_SEC[USB_COUPLING_UNIT]
)
_RECONCILE_TIMEOUT_MARGIN_SEC = 11.25
_NON_OWNER_RECONCILE_BUDGET_SEC = (
    _NON_SYSTEMD_RECONCILE_BUDGET_SEC
    + _MAX_ENABLEMENT_TRANSITIONS * _ENABLEMENT_TRANSITION_BUDGET_SEC
    + _FAILED_RESET_BUDGET_SEC
    + _ACTIVE_TRANSITION_BUDGET_SEC
    + unit_action_timeout_sec(USBGADGET_SERVICE, "restart")
    + _BLUETOOTH_CONTROL_BUDGET_SEC
    + _USB_DIRECT_WAIT_BUDGET_SEC
    + _USB_FAILED_ON_CLEANUP_BUDGET_SEC
)
RECONCILE_SYSTEMD_TIMEOUT_SECONDS = (
    _NON_OWNER_RECONCILE_BUDGET_SEC
    + _OWNER_RECONCILE_BUDGET_SEC
    + _RECONCILE_TIMEOUT_MARGIN_SEC
)
RECONCILE_BROKER_TIMEOUT_SECONDS = RECONCILE_SYSTEMD_TIMEOUT_SECONDS + 10.0
