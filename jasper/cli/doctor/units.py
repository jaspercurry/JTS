# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""jasper-doctor checks — is each systemd unit up, judged from one table.

:data:`UNITS` names every unit these rows judge. Each one is swept for a
``failed`` state, or a stuck ``activating``/``deactivating`` unless it is a
oneshot (``check_service_runtime_state``). A unit with a :class:`UnitRow`
must also be ``active``; the units that share a row share its label, reason,
remedy, core flag and skip rules, and one registered check judges each row.

A unit whose own row reads more than its state (a binary, a STATUS reply,
start-limit values) is judged by that row instead, not here.
"""
from __future__ import annotations

from dataclasses import dataclass

from jasper.audio_routes.source_intent import source_intent_enabled
from jasper.control.restart_broker import SELF_UNIT as _CONTROL_UNIT
from jasper.platform import source_intent_units
from jasper.platform.service_units import (
    AEC_BRIDGE_SERVICE,
    GROUPING_RECONCILE_SERVICE,
    JASPER_VOICE_SERVICE,
    LIBRESPOT_SERVICE,
    SHAIRPORT_SYNC_SERVICE,
    unit_unstable,
)
from jasper.playback_state.music_sources import Source
from ._evidence import evidence
from ._registry import doctor_check
from ._shared import (
    REASON_SOURCE_INTENT_INVALID,
    REASON_SOURCE_OFF,
    REASON_SYSTEMCTL_UNAVAILABLE,
    CheckResult,
    parked_follower_result,
    systemctl_unavailable_result,
)

REASON_UNITS_FAILED_OR_UNSTABLE = "units_failed_or_unstable"
REASON_UNITS_RESTARTED = "units_restarted"


@dataclass(frozen=True)
class UnitRow:
    """A row whose units must be ``active``; any other observed state fails it."""

    label: str
    reason: str
    remedy: str
    core: bool = False
    # The dumb-follower profile stops these while paired: `ok`, not a finding.
    stops_when_parked: bool = False
    # Off in the household's source intent: not expected to run. Drift (still
    # running while off) is the renderer row's finding, not this one's.
    source: Source | None = None
    # Only `inactive` is down: the sweep row owns failed and stuck states, so
    # one down unit is one fail row.
    only_inactive: bool = False


REQUIRED = UnitRow(
    "required units active", "required_unit_inactive",
    "Run `systemctl status <unit>`; a not-found unit means the install did "
    "not finish, so re-run install.sh.",
    core=True, only_inactive=True,
)
MUX = UnitRow(
    "jasper-mux", "mux_not_active",
    "Source selection and guarded handoff are unavailable; fan-in may remain "
    "silent until mux is restarted.",
    core=True, stops_when_parked=True,
)
LIBRESPOT = UnitRow(
    LIBRESPOT_SERVICE, "librespot_not_active",
    "Check: systemctl status librespot",
    stops_when_parked=True, source=Source.SPOTIFY,
)
SHAIRPORT = UnitRow(
    SHAIRPORT_SYNC_SERVICE, "shairport_not_active",
    "Check: journalctl -u shairport-sync",
    stops_when_parked=True, source=Source.AIRPLAY,
)
NQPTP = UnitRow(
    "nqptp", "nqptp_not_active",
    "shairport-sync AP2 will not handshake without nqptp running.",
    stops_when_parked=True, source=Source.AIRPLAY,
)
BLUEALSA = UnitRow(
    "bluealsa", "bluealsa_not_active",
    "Check: journalctl -u bluealsa",
    stops_when_parked=True, source=Source.BLUETOOTH,
)


@dataclass(frozen=True)
class Unit:
    name: str
    # None: optional here — only a failed or stuck state is a finding.
    row: UnitRow | None = None
    # A oneshot sits in `activating` for its whole normal pass; its unit
    # timeout moves a stalled pass to `failed`.
    oneshot: bool = False


# Every name must be on service_units.DOCTOR_UNIT_ROSTER, or the batched
# state read never returns it. Audio-path daemons (fanin, camilla, outputd)
# have rows of their own and stay out.
UNITS: tuple[Unit, ...] = (
    Unit("nginx.service"),
    Unit(JASPER_VOICE_SERVICE),
    Unit(AEC_BRIDGE_SERVICE),
    Unit(_CONTROL_UNIT),
    Unit("jasper-input.service", REQUIRED),
    # A `.path` unit reads `active` while it waits.
    Unit("jasper-accessory-reconcile.path", REQUIRED),
    Unit("jasper-web.socket", REQUIRED),
    Unit("jasper-mux.service", MUX),
    Unit("nqptp.service", NQPTP),
    Unit(SHAIRPORT_SYNC_SERVICE, SHAIRPORT),
    Unit(LIBRESPOT_SERVICE, LIBRESPOT),
    Unit("bluealsa.service", BLUEALSA),
    Unit("bluealsa-aplay.service", BLUEALSA),
    Unit("bt-agent.service"),
    Unit(source_intent_units.USB_COUPLING_UNIT, oneshot=True),
    Unit(GROUPING_RECONCILE_SERVICE, oneshot=True),
    Unit(source_intent_units.RECONCILE_UNIT, oneshot=True),
)


@doctor_check(core=True)
def check_service_runtime_state() -> CheckResult:
    """`failed`, or a non-oneshot stuck in `activating`/`deactivating`, fails
    the row. A non-zero `NRestarts` rides in the detail but is informational
    only — systemd latches the counter until `reset-failed` or reboot."""
    label = "service runtime state"
    states = evidence.unit_states()
    if states is None:
        return systemctl_unavailable_result(label)
    failed: list[str] = []
    restarted: list[str] = []
    for unit in UNITS:
        state = states.get(unit.name) or {}
        active = str(state.get("active_state") or "")
        sub = str(state.get("sub_state") or "")
        result = str(state.get("result") or "")
        try:
            n_restarts = int(state.get("n_restarts") or 0)
        except (TypeError, ValueError):
            n_restarts = 0
        if active == "failed":
            failed.append(
                f"{unit.name} state=failed/{sub or '?'} result={result or '?'}"
            )
        elif unit_unstable(state) and not unit.oneshot:
            failed.append(f"{unit.name} state={active}/{sub or '?'}")
        if n_restarts > 0:
            restarted.append(f"{unit.name} NRestarts={n_restarts}")
    if failed:
        detail = "failed or unstable units: " + ", ".join(failed)
        if restarted:
            detail += "; restarts: " + ", ".join(restarted)
        return CheckResult(
            label, "fail", detail, reason=REASON_UNITS_FAILED_OR_UNSTABLE,
        )
    if restarted:
        return CheckResult(
            label, "ok",
            "no failed or unstable units; restart counts non-zero (cumulative "
            "since the last reset-failed or reboot, not a live fault): "
            + ", ".join(restarted),
            reason=REASON_UNITS_RESTARTED,
        )
    return CheckResult(
        label, "ok",
        f"{len(UNITS)} tracked units have no failed state or restarts",
    )


def judge_row(row: UnitRow) -> CheckResult:
    """The verdict for one :class:`UnitRow` over its units in :data:`UNITS`."""
    if row.stops_when_parked:
        parked = parked_follower_result(row.label)
        if parked is not None:
            return parked
    if row.source is not None:
        try:
            enabled = source_intent_enabled(row.source)
        except RuntimeError as exc:
            # The renderer row of this source fails on it; one fault, one fail.
            return CheckResult(
                row.label, "skipped",
                f"source intent is invalid or unreadable: {exc}",
                reason=REASON_SOURCE_INTENT_INVALID,
            )
        if not enabled:
            return CheckResult(
                row.label, "ok",
                "intentionally off in Playback sources (/sources/)",
                reason=REASON_SOURCE_OFF,
            )
    if evidence.unit_states() is None:
        return systemctl_unavailable_result(row.label)
    down: list[str] = []
    fine: list[str] = []
    unread: list[str] = []
    for unit in (u.name for u in UNITS if u.row is row):
        state = evidence.unit_state(unit)
        if state is None:
            unread.append(unit)
            continue
        active = str(state.get("active_state") or "unknown")
        if active == "active" or (row.only_inactive and active != "inactive"):
            fine.append(f"{unit}={active}")
            continue
        load = str(state.get("load_state") or "loaded")
        down.append(f"{unit} is {active}" + (f"/{load}" if load != "loaded" else ""))
    unread_note = f"; no systemctl record for {', '.join(unread)}" if unread else ""
    if down:
        return CheckResult(
            row.label, "fail",
            ", ".join(down) + ". " + row.remedy + unread_note,
            reason=row.reason,
        )
    if not fine:
        return CheckResult(
            row.label, "skipped",
            "no systemctl record for " + ", ".join(unread),
            reason=REASON_SYSTEMCTL_UNAVAILABLE,
        )
    return CheckResult(row.label, "ok", ", ".join(fine) + unread_note)


def _register(row: UnitRow) -> None:
    def check() -> CheckResult:
        return judge_row(row)

    check.__name__ = check.__qualname__ = (
        "check_" + row.label.split(".")[0].replace("-", "_").replace(" ", "_")
    )
    doctor_check(label=row.label, core=row.core)(check)


for _row in dict.fromkeys(u.row for u in UNITS if u.row is not None):
    _register(_row)
