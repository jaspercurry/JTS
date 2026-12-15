# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""jasper-doctor checks — is each systemd unit up, judged from one table,
and is the speaker making sound (jasper-control's signal-path verdict).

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

from jasper.accessories import status as accessory_status
from jasper.local_sources.source_intent import source_intent_enabled
from jasper.platform.restart_broker import SELF_UNIT as _CONTROL_UNIT
from jasper.platform import source_intent_units
from jasper.platform.service_units import (
    AEC_BRIDGE_SERVICE,
    GROUPING_RECONCILE_SERVICE,
    JASPER_VOICE_SERVICE,
    LIBRESPOT_SERVICE,
    SHAIRPORT_SYNC_SERVICE,
    unit_unstable,
)
from jasper.local_sources.music_sources import Source
from jasper.voice.input_presence import voice_parked_no_mic
from jasper.voice.provider_state import read_active_provider_state
from ._evidence import evidence
from ._registry import doctor_check
from ._shared import (
    REASON_SOURCE_INTENT_INVALID,
    REASON_SOURCE_OFF,
    REASON_SYSTEMCTL_UNAVAILABLE,
    REASON_VOICE_UNIT_NOT_FULL_PROFILE,
    CheckResult,
    control_signal_path,
    parked_follower_result,
    silence_unobserved,
    speaker_silence_code,
    systemctl_unavailable_result,
)

REASON_UNITS_FAILED_OR_UNSTABLE = "units_failed_or_unstable"
REASON_UNITS_RESTARTED = "units_restarted"

REASON_ACCESSORY_BRIDGE_RESTART_LOOP = "accessory_bridge_restart_loop"
REASON_ACCESSORY_MIC_NOT_READY = "accessory_mic_not_ready"
REASON_ACCESSORY_MIC_NOT_ARMED = "accessory_mic_not_armed"
REASON_ACCESSORY_STATUS_UNAVAILABLE = "accessory_status_unavailable"
REASON_ACCESSORY_BRIDGES_NOT_CONFIGURED = "accessory_bridges_not_configured"

REASON_VOICE_UNIT_UNOBSERVED = "voice_unit_unobserved"
REASON_VOICE_UNIT_PARKED_NO_INPUT = "voice_unit_parked_no_voice_input"
REASON_VOICE_UNIT_INACTIVE = "voice_unit_inactive"
REASON_VOICE_UNIT_INACTIVE_PAIRED_REMOTE = "voice_unit_inactive_paired_remote"
REASON_VOICE_UNIT_NO_PROVIDER = "voice_unit_no_provider_configured"
REASON_SIGNAL_PATH_UNOBSERVED = "signal_path_unobserved"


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


@doctor_check(core=True)
def check_accessory_bridges() -> CheckResult:
    """jasper-input's bridges (ADR-0225) each restart independently, so a
    bridge stuck in restart backoff never fails the unit itself —
    ``check_required_units_active`` sees jasper-input.service happily
    ``active`` while one bridge loops. ``last_error`` in the published
    status is set only while a bridge waits out its backoff, so it is the
    live "looping now" signal, not the cumulative ``restarts`` count.

    Each armed or registered accessory mic also reports its readiness here. A
    remote asleep is ``disconnected``, which is normal; under any other
    not-ready code a hold cannot stream for as long as it lasts. A registered
    remote the reconciler has not armed is its own warning (ADR-0372).
    """
    label = "accessory bridges"
    snap = accessory_status.snapshot()
    mics = accessory_status.mic_readiness(
        evidence.mic_presence().accessory_sources, snap,
    )
    unarmed = [
        f"{source} ({mic['not_ready']})"
        for source, mic in mics.items() if not mic["armed"]
    ]
    if not snap["published"] and not unarmed:
        return CheckResult(
            label, "skipped",
            "no accessory status published — see 'required units active' "
            "if jasper-input is down",
            reason=REASON_ACCESSORY_STATUS_UNAVAILABLE,
        )
    bridges = snap["bridges"]
    if not bridges and not unarmed:
        return CheckResult(
            label, "skipped", "no accessory bridges configured",
            reason=REASON_ACCESSORY_BRIDGES_NOT_CONFIGURED,
        )
    looping = sorted(
        name for name, entry in bridges.items()
        if entry.get("last_error") is not None
    )
    if looping:
        return CheckResult(
            label, "warn",
            "bridges in restart backoff: " + ", ".join(
                f"{name} ({bridges[name]['last_error']})" for name in looping
            ),
            reason=REASON_ACCESSORY_BRIDGE_RESTART_LOOP,
        )
    if unarmed:
        return CheckResult(
            label, "warn",
            "push-to-talk mic registered but not armed: " + ", ".join(unarmed)
            + " — `journalctl -u jasper-accessory-reconcile` names why",
            reason=REASON_ACCESSORY_MIC_NOT_ARMED,
        )
    faults = [
        f"{source} ({mic['not_ready']})" for source, mic in mics.items()
        if mic["not_ready"] not in (None, accessory_status.MIC_NOT_READY_DISCONNECTED)
    ]
    if faults:
        return CheckResult(
            label, "warn",
            "armed push-to-talk mic not ready: " + ", ".join(faults),
            reason=REASON_ACCESSORY_MIC_NOT_READY,
        )
    armed = "".join(
        f"; {source} armed, "
        + ("ready" if mic["ready"] else f"not ready ({mic['not_ready']})")
        for source, mic in mics.items()
    )
    return CheckResult(
        label, "ok",
        f"{len(bridges)} accessory bridges running with no restart loop{armed}",
    )


_VOICE_UNIT = JASPER_VOICE_SERVICE


@doctor_check(core=True)
def check_voice_unit_running() -> CheckResult:
    """jasper-voice is up on a box whose speaker should be able to answer.

    The gap: ``check_service_runtime_state`` counts only ``failed`` and
    stuck-mid-transition units, so an ``inactive`` jasper-voice — including
    one parked by ``RestartPreventExitStatus=66 78`` — produced no row.

    What goes silent here is the ASSISTANT; music still plays with the voice
    daemon down, so this row never claims ``speaker_silent``.

    Severity follows the tier. A full box runs an always-on wake loop, so
    ``inactive`` fails. A streambox runs the assistant only while a
    mic-bearing remote is armed (ADR-0217, ADR-0372): with none armed the
    state is correct and reads ``skipped``, and with one armed ``inactive``
    warns —
    the remote's talk button gets no answer, but the reconciler that owns
    that lifecycle may still be mid-pass.

    Three other states are not a fault on either tier: the unit's
    ``ConditionPathExists=!/var/lib/jasper/voice-input-absent`` parks it
    ``inactive`` on a box the AEC reconciler found to have neither a local
    nor an accessory mic, a box the ``/voice`` wizard has not given a
    provider parks it on ``EX_CONFIG`` under ``RestartPreventExitStatus``,
    and a unit systemd cannot load was not observed.
    """
    label = "voice daemon running"
    streambox = evidence.install_profile_is_streambox()
    if evidence.streambox_awaiting_accessory():
        return CheckResult(
            label, "skipped",
            "streambox tier with no mic-bearing remote armed — the "
            "assistant runs only while one is",
            reason=REASON_VOICE_UNIT_NOT_FULL_PROFILE,
        )
    state = evidence.unit_state(_VOICE_UNIT)
    if state is None or str(state.get("load_state") or "") != "loaded":
        return CheckResult(
            label, "skipped",
            f"{_VOICE_UNIT} not observable — systemctl unavailable, or the "
            "unit is not installed",
            reason=REASON_VOICE_UNIT_UNOBSERVED,
        )
    active = str(state.get("active_state") or "")
    if active != "inactive":
        return CheckResult(
            label, "ok",
            f"{_VOICE_UNIT} is {active} — a failed or stuck unit is "
            "`service runtime state`'s row",
        )
    if voice_parked_no_mic():
        return CheckResult(
            label, "skipped",
            f"{_VOICE_UNIT} parked by its voice-input gate — the AEC "
            "reconciler found neither a local nor an armed accessory mic",
            reason=REASON_VOICE_UNIT_PARKED_NO_INPUT,
        )
    # Only a file that says nothing: an unreadable or invalid one is a
    # bad read, not a box that has yet to choose, so it falls through.
    if read_active_provider_state().status in ("unset", "missing"):
        return CheckResult(
            label, "skipped",
            f"{_VOICE_UNIT} parked with no voice provider chosen yet — "
            "visit /assistant/voice/ to pick one",
            reason=REASON_VOICE_UNIT_NO_PROVIDER,
        )
    if streambox:
        return CheckResult(
            label, "warn",
            f"{_VOICE_UNIT} is inactive while a mic-bearing remote is armed, "
            "so the remote's talk button gets no answer. "
            "`journalctl -u jasper-accessory-reconcile` names why the "
            "reconciler that owns this unit's lifecycle did not start it.",
            reason=REASON_VOICE_UNIT_INACTIVE_PAIRED_REMOTE,
        )
    return CheckResult(
        label, "fail",
        f"{_VOICE_UNIT} is inactive (not failed) on the full profile, so no "
        "wake word gets an answer. `systemctl status jasper-voice` names "
        "which of the parking exits it took (66 = mic could not be opened); "
        "otherwise `systemctl start jasper-voice`.",
        reason=REASON_VOICE_UNIT_INACTIVE,
    )


@doctor_check(core=True)
def check_speaker_silence() -> CheckResult:
    """The doctor's silence lead: jasper-control's own signal-path verdict,
    the same block the /system dashboard headline renders, so the two surfaces
    cannot disagree. ``reason`` IS the published code. ``warn``, never ``fail``
    — ``speaker_silent`` leads the summary without touching severity or exit
    code (jasper/platform/doctor_contract.py). With no verdict published the row skips
    and this run's own unit-state rows lead instead.
    """
    label = "speaker silence"
    signal_path = control_signal_path()
    code = speaker_silence_code()
    if code:
        headline = str(signal_path.get("headline") or "").strip()
        return CheckResult(
            label, "warn",
            "jasper-control reports the speaker emitting nothing: "
            f"{headline or code}",
            speaker_silent=True, reason=code,
        )
    if silence_unobserved():
        return CheckResult(
            label, "skipped",
            "jasper-control published no signal-path verdict; silence is "
            "judged from this run's own unit-state rows",
            reason=REASON_SIGNAL_PATH_UNOBSERVED,
        )
    playing = str(signal_path.get("code") or "")
    return CheckResult(
        label, "ok",
        f"jasper-control reports audio reaching the speaker ({playing})",
        reason=playing,
    )
