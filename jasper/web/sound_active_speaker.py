# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Output-hardware, topology and active-speaker commissioning payloads.

:mod:`jasper.web.sound_setup` owns the HTTP surface and imports the builders
here.
"""

from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
from typing import TYPE_CHECKING, Any, Callable, Mapping

if TYPE_CHECKING:
    from jasper.active_speaker.tune.candidate import MeasuredCrossoverCandidate

from jasper.active_speaker.rounds import setup_steps
from jasper.active_speaker.declaration import draft as design_draft_store
from jasper.active_speaker.graph.output_route import (
    ActiveLaneCapabilityGap, UnrecognizedDacProfile, active_lane_capability_gap,
    active_playback_route_capability,
)
from jasper.active_speaker.rounds.handoff import build_tuning_handoff
from jasper.active_speaker.plan.programs import program_entries

from jasper.output.config_txt import DEFAULT_BOOT_CONFIG_PATH
from jasper.output.hat_eeprom import DEFAULT_HAT_DIR
from jasper.output.i2s_hat import (
    DEFAULT_I2S_HAT_INTENT_PATH,
    detected_i2s_hat_profile,
    read_i2s_hat_intent,
    render_i2s_hat_boot_config,
    selectable_i2s_hat_profiles,
    write_i2s_hat_intent,
)
from jasper.active_speaker.rear.audition import AUDITION_LAYER_REAR_COMPARE, audition_summary
from jasper.active_speaker.rear.compare import rear_compare_level
from jasper.active_speaker.graph.rear_stage import (
    REAR_CALIBRATION_INVALID, RearCalibrationError, read_rear_calibration, rear_is_silent,
)
from ..control.service_restart import bonded_follower_active
from jasper.platform.log_event import log_event
from jasper.platform import restart_broker, wire
from jasper.platform.paths import I2S_HAT_REBOOT_REQUIRED_PATH
from jasper.platform.uds import mux_socket_command
from jasper.output.topology import OutputTopology, OutputTopologyError
from jasper.output.topology_store import (
    load_output_topology,
    new_topology_draft,
    load_output_topology_snapshot,
    output_topology_mutation,
)
from jasper.output.classify import load_state as load_output_hardware_state
from jasper.audio_hardware.output_topology_runtime import RECONCILE_UNIT, reset_to_unconfigured, trigger_reconcile

from .sound_profile_apply import _sound_state_write_lock

logger = logging.getLogger(__name__)


class OutputTopologyCapabilityBlocked(ValueError):
    """A posted layout needs hardware this DAC does not have. A ValueError so the POST
    dispatcher answers 400 ``{"error": ...}``, which the page renders as a layout
    error while keeping the unsaved draft on screen."""

    def __init__(self, code: str, message: str) -> None:
        self.code = code
        super().__init__(message)


def _output_hardware_dict() -> dict[str, Any] | None:
    """The live output-hardware state as JSON-ready data, or ``None``: the attachment
    observed now, apart from the topology's own ``hardware`` block, which is the saved
    speaker contract."""
    hardware = load_output_hardware_state()
    return hardware.to_dict() if hardware is not None else None


def _i2s_hat_payload(
    *,
    intent_path: str | Path = DEFAULT_I2S_HAT_INTENT_PATH,
    boot_config_path: str | Path = DEFAULT_BOOT_CONFIG_PATH,
    hat_dir: str | Path = DEFAULT_HAT_DIR,
) -> dict[str, Any]:
    profiles = selectable_i2s_hat_profiles()
    hardware = _output_hardware_dict() or {}
    topology = str(
        (hardware.get("usb_data_role") or {}).get("board_topology") or "unknown"
    )
    available = topology in {"shared_otg_port", "separate_host_ports"}
    reason = ""
    if not available:
        reason = "I²S HAT setup requires a recognized Raspberry Pi."
    intent_error = ""
    try:
        desired_profile_id = read_i2s_hat_intent(intent_path)
    except (OSError, UnicodeError, ValueError) as exc:
        desired_profile_id = None
        intent_error = str(exc)
    # A HAT that names itself in its EEPROM is reconciled without the operator
    # choosing anything, so the wizard reports it instead of offering it. On a
    # board the reconciler will not manage, it reports nothing.
    detected = detected_i2s_hat_profile(hat_dir) if available else None
    resolved_id = detected.id if detected is not None else desired_profile_id
    warnings = []
    if available and resolved_id is not None:
        try:
            _, _, collision = render_i2s_hat_boot_config(
                Path(boot_config_path).read_text(encoding="utf-8"), resolved_id
            )
        except (OSError, ValueError):
            collision = None
        if collision is not None:
            warnings = [
                f"A line for another sound card ({overlay}) was added by hand to "
                "the speaker's boot settings, and it blocks this HAT. Remove that "
                "line from a computer. Then restart the speaker."
                for overlay in collision.colliding_overlays
            ]
    return {
        "visibility": "visible",
        "available": available,
        "shared_usb_data_port": topology == "shared_otg_port",
        "reason": reason,
        "intent_error": intent_error,
        "profiles": [{"id": p.id, "label": p.label} for p in profiles],
        "desired_profile_id": desired_profile_id,
        "detected_profile_id": detected.id if detected is not None else None,
        "detected_label": detected.label if detected is not None else "",
        "warnings": warnings,
        "restart_required": Path(I2S_HAT_REBOOT_REQUIRED_PATH).is_file(),
    }


def _save_i2s_hat_payload(
    profile_id: str | None,
) -> tuple[dict[str, Any], Mapping[str, Any]]:
    with _sound_state_write_lock:
        status = _i2s_hat_payload()
        if not status["available"]:
            raise ValueError(status["reason"] or "I²S HAT setup is unavailable")
        write_i2s_hat_intent(profile_id)
        try:
            result = restart_broker.manage_units(
                RECONCILE_UNIT,
                verb="start",
                reason="sound i2s hat setting",
                no_block=False,
                # Over the unit's TimeoutStartSec=50s, under the 65s
                # proxy_read_timeout on /sound/.
                timeout=55.0,
            )
        except (OSError, RuntimeError) as exc:
            result = {"ok": False, "error": str(exc)}
        payload = _i2s_hat_payload()
    outcome = "applied" if result.get("ok") else "error"
    log_event(logger, "sound.i2s_hat", result=outcome, desired=profile_id or "auto")
    return payload, result


def _output_topology_payload() -> dict[str, Any]:
    topology = load_output_topology_snapshot().topology
    observed_hardware = load_output_hardware_state()
    return {
        "output_topology": topology.to_dict(include_evaluation=True),
        "output_hardware": (
            observed_hardware.to_dict() if observed_hardware is not None else None
        ),
        "i2s_hat": _i2s_hat_payload(),
    }


def _refuse_undrivable_layout(topology: OutputTopology) -> None:
    """Refuse layouts outside the DAC's declared active route capacity."""
    gap = active_lane_capability_gap(topology)
    if isinstance(gap, UnrecognizedDacProfile):
        return
    route = active_playback_route_capability(topology)
    if isinstance(gap, ActiveLaneCapabilityGap):
        reason = "dac_no_active_lane"
        message = (
            f"{gap.device_label} does not support the active speaker lane. Active "
            "crossover and subwoofer layouts need an active-capable DAC; choose "
            "\"Normal speaker\" for this hardware (a normal speaker gets the whole "
            "signal on every output — only safe when the speaker has its own "
            "crossover), or attach an active-capable DAC."
        )
    else:
        blocker = next((issue for issue in route.issues if issue["severity"] == "blocker"), None)
        if blocker is None:
            return
        reason, message = blocker["code"], blocker["message"]
    log_event(
        logger, "sound.output_topology_save", level=logging.WARNING,
        result="blocked", reason=reason, device_id=topology.hardware.device_id,
        topology_id=topology.topology_id,
        required_active_output_count=route.required_active_output_count,
        transport_channel_count=route.transport_channel_count,
        subwoofer_supported=route.subwoofer_supported,
    )
    raise OutputTopologyCapabilityBlocked(reason, message)


def _refuse_duplicate_physical_outputs(topology: OutputTopology) -> None:
    """The channel selector never disables an already-used output (a 3+ channel
    group could not otherwise swap two drivers without parking one on a spare
    channel first), so this is the only gate against two channels sharing a
    physical_output_index. Unassigned channels are a supported stored state:
    the page saves a draft at every card (#2145)."""

    blockers = [
        issue for issue in topology.evaluation()["blockers"]
        if issue["code"] == "duplicate_physical_output"
    ]
    if blockers:
        raise OutputTopologyError(blockers[0]["message"])


def _save_output_topology_payload(raw: dict[str, Any]) -> dict[str, Any]:
    """Save speaker intent, parking audio when the layout changes."""

    from jasper.active_speaker.tune.apply.converge import park_and_commit_topology  # lazy: import cost

    with output_topology_mutation() as mutation:
        raw_topology = raw.get("output_topology", raw)
        topology = OutputTopology.from_mapping(raw_topology)
        replacement: OutputTopology | None = topology
        try:
            prior = mutation.snapshot().topology
        except OutputTopologyError:
            # A corrupt layout names no route that plays: always park, as a reset does.
            prior, replacement = new_topology_draft(), None
        _refuse_duplicate_physical_outputs(topology)
        _refuse_undrivable_layout(topology)
        def commit_topology() -> OutputTopology:
            mutation.save(topology)
            return topology

        runtime = park_and_commit_topology(
            prior, commit_topology, replacement=replacement,
        )
        reconcile = trigger_reconcile(reason="output_topology_save")
        if not reconcile.get("ok"):
            log_event(
                logger,
                "sound.output_topology_save_reconcile",
                level=logging.WARNING,
                unit=RECONCILE_UNIT,
                error=reconcile.get("error"),
                converging=reconcile.get("converging"),
            )
        convergence = runtime.convergence
        if not convergence.ok and reconcile.get("ok"):
            # Only the reconciler's pass writes the flat graph of a new layout. A ``replacement`` that is equal
            # parks nothing, so outputd stays up.
            convergence = park_and_commit_topology(
                topology, lambda: topology, replacement=topology,
            ).convergence
    evaluation = topology.evaluation()
    log_event(
        logger,
        "sound.output_topology_save",
        topology_id=topology.topology_id,
        status=evaluation["status"],
        device_id=topology.hardware.device_id,
        groups=len(topology.speaker_groups),
        assigned_outputs=evaluation["assigned_output_count"],
        blockers=len(evaluation["blockers"]),
        warnings=len(evaluation["warnings"]),
        runtime_convergence_ok=convergence.ok,
        live_applied=convergence.live_applied,
        parked=runtime.parked.live_applied,
        reconcile_ok=reconcile.get("ok"),
        reconcile_converging=reconcile.get("converging"),
    )
    if reconcile.get("converging"):
        # The reconciler outlived trigger_reconcile's wait (#3094). The coupling pass after it loads the graph, but
        # not when a measurement run put the graph of the old layout back before that: then a second save does it.
        save = {
            "status": "converging",
            "message": (
                "Speaker layout was saved and is still applying. "
                "Check Status in a moment."
            ),
        }
    elif not convergence.ok or not reconcile.get("ok"):
        save = {
            "status": "needs_attention",
            "message": (
                "Speaker layout was saved, but audio remains off. "
                "Open Status before continuing."
            ),
        }
    else:
        save = {"status": "saved", "message": "Saved speaker layout."}
    return {
        **_output_topology_payload(),
        "runtime_convergence": convergence.to_dict(),
        "reconcile": reconcile,
        "save": save,
    }


_RESET_MESSAGES = {
    "reset": "Speaker setup was reset. Audio is off until you choose a speaker layout.",
    "converging": "Speaker setup was reset and is still applying. Check Status in a moment.",
    "needs_attention": (
        "Speaker setup was reset and audio is off. JTS could not finish "
        "setup cleanup; open Status before continuing."
    ),
}


def _reset_output_topology_payload(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Clear speaker setup to a silent unconfigured topology. No flat graph loads."""

    if not isinstance(raw, Mapping):
        raise ValueError("reset request must be an object")
    outcome = reset_to_unconfigured()
    status = outcome["status"]
    return {
        **_output_topology_payload(),
        "reset": {"status": status, "message": _RESET_MESSAGES[status]},
        "saved": True,
        "runtime_convergence": outcome["runtime_convergence"],
        "reconcile": outcome["reconcile"],
    }


def _active_speaker_tuning_handoff_payload(program_id: str = "speaker") -> dict[str, Any]:
    payload = build_tuning_handoff(
        commissioning_view=setup_steps.load_commissioning_view(),
        design_draft=design_draft_store.load_design_draft(),
        program_id=program_id,
    )
    log_event(
        logger,
        "sound.active_speaker_tuning_handoff",
        status=str(payload["status"]),
        reason=str(payload["reason"]),
        design_draft_revision=str(payload["binding"]["design_draft_revision"]),
    )
    return payload


async def _active_speaker_restore_auto_source(*, reason: str) -> dict[str, Any]:
    """Best-effort return from setup-only routing to normal latest-source-wins."""

    try:
        payload = await mux_socket_command(wire.MUX_AUTO)
    except (OSError, RuntimeError, UnicodeError, json.JSONDecodeError) as exc:
        log_event(
            logger,
            "sound.active_speaker_source_auto",
            level=logging.WARNING,
            action="restore",
            reason=reason,
            status="failed",
            error=exc,
        )
        return {
            "status": "failed",
            "reason": reason,
            "error": str(exc),
        }
    log_event(
        logger,
        "sound.active_speaker_source_auto",
        action="restore",
        reason=reason,
        status="ok",
        mode=str(payload.get("mode")),
        active_source=str(payload.get("active_source")),
        test_source=str(payload.get("test_source")),
    )
    return {
        "status": "ok",
        "reason": reason,
        "state": payload,
    }


def _active_speaker_baseline_profile_payload() -> dict[str, Any]:
    from jasper.active_speaker.tune.review import compile_commissioning_profile  # lazy: import cost
    from jasper.active_speaker.tune.applied import load_applied_baseline_profile_state  # lazy: import cost

    topology = load_output_topology()
    payload = compile_commissioning_profile(applied_profile=load_applied_baseline_profile_state(), topology=topology)
    log_event(
        logger,
        "sound.active_speaker_baseline_profile",
        action="status",
        status=str(payload.get("status")),
        may_compile=str(bool((payload.get("permissions") or {}).get("may_compile"))),
        issue_count=len(payload.get("issues") or []),
        config=str((payload.get("config") or {}).get("basename")),
    )
    return {**payload, "tuning_programs": program_entries(topology)}


async def _active_speaker_baseline_profile_apply_payload(
    *,
    candidate: "MeasuredCrossoverCandidate | None" = None,
    camilla_factory: Callable[[], Any],
) -> dict[str, Any]:
    """Apply the active-speaker baseline profile through DSP apply."""

    from jasper.active_speaker.tune.apply.candidate import apply_candidate  # lazy: import cost

    payload = await apply_candidate(
        candidate,
        camilla_factory=camilla_factory,
        validate_before_load=True,
    )
    if (payload.get("apply") or {}).get("result") == "success":
        payload["reconcile"] = await asyncio.to_thread(trigger_reconcile, reason="baseline_apply")
        if payload["reconcile"].get("ok"):
            payload["source_selection_restore"] = await _active_speaker_restore_auto_source(
                reason="baseline_apply",
            )
        else:
            issue = {"code": "output_route_not_ready", "message": "The configuration is saved, but the audio output is not ready. Try Save to speaker again."}
            payload = {**payload, "status": "needs_attention", "issues": [*payload.get("issues", []), issue]}
    log_event(
        logger,
        "sound.active_speaker_baseline_profile",
        action="apply",
        status=str(payload.get("status")),
        apply_result=str((payload.get("apply") or {}).get("result")),
        issue_count=len(payload.get("issues") or []),
        source_restore=str((payload.get("source_selection_restore") or {}).get("status")),
    )
    return payload


def _applied_rear_reason(section: Any) -> str:
    try:
        return "rear_muted_in_tune" if rear_is_silent(read_rear_calibration(section)) else ""
    except RearCalibrationError:
        return REAR_CALIBRATION_INVALID


def _cardioid_compare_payload(*, cached_only: bool = False) -> dict[str, Any]:
    from jasper.active_speaker.tune.applied import (  # lazy: import cost
        applied_layer_names, load_applied_baseline_profile_state,
    )
    from jasper.active_speaker.rounds.status import rear_basis_stale  # lazy: import cost

    applied = load_applied_baseline_profile_state()
    layers = applied_layer_names(applied)
    rear = (applied or {}).get("recomposition_snapshot", {}).get("rear_calibration", {})
    topology = load_output_topology()
    reason = ("follower" if bonded_follower_active() else
              "no_rear_output" if not any(c.output_variant == "rear"
                  for g in topology.speaker_groups for c in g.channels) else
              "no_applied_profile" if not applied else
              "no_rear_layer" if not layers["rear"] else
              _applied_rear_reason(rear))
    stale = rear_basis_stale(rear) if not reason else None
    session = audition_summary()
    if session and session["layer"] != AUDITION_LAYER_REAR_COMPARE:
        session = None
    return {"available": not reason, "reason": reason,
            "state": session["state"] if session else "normal",
            "tune": {"label": "Current tune", "layers": [k for k, v in layers.items() if v],
                     "applied_at": (applied or {}).get("applied_at"),
                     **({"rear_basis_stale": stale} if stale else {})},
            "level_match": rear_compare_level(cached_only=cached_only),
            "expires_in_s": session["expires_in_s"] if session else None}
