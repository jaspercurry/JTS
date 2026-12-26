# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Resolve crossover session inputs before capture starts."""

from __future__ import annotations

import logging
from dataclasses import asdict, dataclass, field
from typing import Any, Mapping

from jasper.platform.log_event import log_event
from jasper.active_speaker.declaration.crossover_preview import build_crossover_preview
from jasper.active_speaker.declaration.preset import DRIVER_ROLES_BY_WAY, required_driver_roles
from jasper.active_speaker.declaration.draft import declared_driver_spacing_m
from jasper.active_speaker.declaration.excitation_limits import (
    ExcitationSafetyPlanError,
    ExcitationSafetyPlanRefusal,
    driver_cap_dbfs,
    require_driver_measurement_inputs,
)

from ..refusals import (
    REASON_DRIVER_SENSITIVITY_UNDECLARED,
    REASON_MEASUREMENT_TARGETS_MISSING,
    REASON_PROGRAM_MEASUREMENT_INPUTS_INVALID,
    REASON_REGISTRY,
    REASON_SPEAKER_SHAPE_UNSUPPORTED,
    REASON_WALK_LAYOUT_UNSUPPORTED_FOR_PER_DRIVER_PROGRAMS,
    CrossoverV2Refused,
    driver_sensitivity_undeclared_message,
)
from jasper.output.topology import topology_is_subless_passive_mains
from jasper.output.speaker_layout import measurement_target_id
from jasper.active_speaker.declaration.driver_fields import BASELINE_TOPOLOGY_CHANGED
from jasper.active_speaker.declaration.draft_inputs import declared_by_target
from jasper.active_speaker.graph.output_route import resolve_active_playback_device
from jasper.audio_measurement.stimulus.program import RoleBand

__all__ = [
    "V2ConductorContext",
    "declaration_refusals",
    "ensure_crossover_preview_ready",
    "measurement_role_channels",
    "published_driver_caps",
    "resolve_conductor_context",
]

logger = logging.getLogger(__name__)
_BOX_NOT_READY = "measure_box_not_ready"
_PROTECTION_INVALID = "driver_protection_invalid"


def driver_spacing_source(draft: Mapping[str, Any]) -> str:
    return "unknown" if declared_driver_spacing_m(draft) is None else "declared"


@dataclass(frozen=True)
class V2ConductorContext:
    preset: Any
    roles_bands: tuple
    #: The declared crossover corner; ``None`` on a 1-way main, which has none.
    fc_hz: float | None
    driver_caps_dbfs: dict[str, float]
    # Per-target longest admissible ONE sweep, seconds.
    driver_sweep_duration_limits_s: dict[str, float]
    #: Measurement target id -> target fingerprint, one entry per physical driver
    #: output. :attr:`role_channels` stays many-to-one: a role's channel reaches
    #: its rear output too.
    role_targets: dict[str, str]
    safety_profile: Mapping[str, Any]
    #: The declared woofer<->tweeter acoustic-center spacing, in metres, or
    #: ``None`` when undeclared (no parallax correction).
    driver_spacing_m: float | None
    #: "declared" or "unknown": keeps an absent declaration apart from a declared
    #: zero spacing. Disclosure only.
    driver_spacing_source: str
    topology: Any
    playback_device: str
    role_channels: dict[str, int]
    #: Per-target permitted excitation band, from the resolver the caps come
    #: from; keyed like :attr:`role_targets`, so a rear woofer has its own.
    driver_bands: dict[str, Any] = field(default_factory=dict)
    # Per-target declared radiating diameter in mm, the ka/beaming prior:
    # disclosure, never a bound.
    radiating_diameter_mm_by_target: dict[str, float] = field(default_factory=dict)
    # Per-role confirmed ``measurement_band_hz``, Hz. A role with a gap is left
    # out, never a refused session.
    measurement_band_hz_by_role: Mapping[str, tuple[float, float]] = field(
        default_factory=dict
    )


def measurement_role_channels(preset: Any) -> dict[str, int]:
    return {role: channel for channel, role in enumerate(required_driver_roles(preset.way_count))}


def ensure_crossover_preview_ready(design_draft: Mapping[str, Any] | None = None) -> dict[str, Any]:
    """Refuse incomplete declarations before capture preset resolution."""
    from jasper.active_speaker.declaration.draft import load_design_draft  # lazy: reader boundary is patched by conductor tests

    preview = build_crossover_preview(load_design_draft() if design_draft is None else design_draft)
    if preview.get("status") != "ready":
        messages = [
            str(issue.get("message") or issue.get("code"))
            for issue in (preview.get("issues") or [])
            if isinstance(issue, Mapping) and issue.get("severity") == "blocker"
        ]
        raise CrossoverV2Refused(
            "the crossover preview is not ready for measurement; finish "
            "speaker setup at /sound/ first"
            + (": " + "; ".join(messages[:2]) if messages else ""),
            code=_BOX_NOT_READY,
        )
    return preview


def _cap_refused(target_id: str, exc: ValueError) -> CrossoverV2Refused:
    """The door's refusal for a driver whose cap cannot be resolved (ADR-0382)."""
    if isinstance(exc, ExcitationSafetyPlanError) and exc.code == ExcitationSafetyPlanRefusal.SENSITIVITY_UNDECLARED.value:
        return CrossoverV2Refused(
            driver_sensitivity_undeclared_message(exc.detail["undeclared_roles"], exc.detail["disagreeing_roles"]),
            code=REASON_DRIVER_SENSITIVITY_UNDECLARED,
        )
    return CrossoverV2Refused(f"the {target_id}'s safe excitation limits could not be resolved", code=_BOX_NOT_READY)


def _driver_cap(safety_profile: Mapping[str, Any], target_id: str,
                fingerprint: str) -> tuple[float, str] | CrossoverV2Refused:
    """One driver's program-path cap and its ``cap_source``, or the door's refusal of it (ADR-0382)."""
    try:
        return driver_cap_dbfs(safety_profile, fingerprint)
    except (ExcitationSafetyPlanError, ValueError) as exc:
        return _cap_refused(target_id, exc)


def published_driver_caps(
    safety_profile: Mapping[str, Any], target_fingerprints: Mapping[str, str],
) -> dict[str, dict[str, Any]]:
    """Each driver's program-path ``cap_dbfs`` and ``cap_source``, or the registry code refusing it."""
    caps: dict[str, dict[str, Any]] = {}
    for target_id, fingerprint in target_fingerprints.items():
        cap = _driver_cap(safety_profile, target_id, fingerprint)
        caps[target_id] = ({"cap_dbfs": None, "cap_source": None, "reason": cap.code}
                           if isinstance(cap, CrossoverV2Refused) else {"cap_dbfs": cap[0], "cap_source": cap[1]})
    return caps


def declaration_refusals(safety_profile: Mapping[str, Any]) -> list[CrossoverV2Refused]:
    """The door's refusals of this declaration, each once: its measurement inputs with the driver
    issues they list (ADR-0323 §2), else each driver's cap (ADR-0382)."""
    try:
        require_driver_measurement_inputs(safety_profile)
    except ExcitationSafetyPlanError:
        code = REASON_PROGRAM_MEASUREMENT_INPUTS_INVALID
        return [CrossoverV2Refused(REASON_REGISTRY[code].message, code=code, issues=[
            issue for issue in safety_profile.get("issues", ()) if issue["severity"] == "blocker"])]
    caps = [_driver_cap(safety_profile, target["target_id"], target["target_fingerprint"])
            for target in safety_profile["targets"]]
    return list({str(cap): cap for cap in caps if isinstance(cap, CrossoverV2Refused)}.values())


def _require_one_set_of_numbers(
    safety_profile: Mapping[str, Any], target_id: str, outputs: Mapping[str, str],
) -> None:
    """Refuse a role whose outputs would give the session different protection numbers (ADR-0477)."""
    from jasper.active_speaker.graph.branch_chain import confirmed_protection_sections  # lazy: import cost (NumPy)
    from jasper.active_speaker.declaration.excitation_limits import (  # lazy: test_correction_crossover_v2_conductor_context patches excitation_safety_plan
        effective_sweep_duration_limit_s,
        resolve_driver_excitation_ceilings,
    )

    read: dict[str, dict[str, Any]] = {}
    for output, fingerprint in outputs.items():
        try:
            band, cap = resolve_driver_excitation_ceilings(safety_profile, fingerprint)
            sweep_s = effective_sweep_duration_limit_s(safety_profile, fingerprint)
        except (ExcitationSafetyPlanError, ValueError) as exc:
            raise _cap_refused(target_id, exc) from exc
        try:
            (sections,) = confirmed_protection_sections(safety_profile, {target_id: fingerprint}).values()
        except ValueError as exc:
            raise CrossoverV2Refused(REASON_REGISTRY[_PROTECTION_INVALID].message, code=_PROTECTION_INVALID) from exc
        read[output] = {"protective_filter": [asdict(section) for section in sections],
                        "band": [band.lower_hz, band.upper_hz], "cap": cap, "sweep_duration_limit": sweep_s}
    for number, unit in (("protective_filter", "Hz"), ("band", "Hz"), ("cap", "dBFS"), ("sweep_duration_limit", "s")):
        values = {output: numbers[number] for output, numbers in read.items()}
        if any(value != next(iter(values.values())) for value in values.values()):
            raise CrossoverV2Refused(REASON_REGISTRY[_PROTECTION_INVALID].message, code=_PROTECTION_INVALID,
                                     evidence={"role": target_id, "number": number, "unit": unit, "outputs": values})


def resolve_conductor_context(status: Mapping[str, Any], *, topology: Any = None) -> V2ConductorContext:
    """Resolve confirmed limits before capture starts, not at play time."""
    from jasper.active_speaker.declaration.commission_preset import resolve_commission_preset  # lazy: test_correction_crossover_v2_conductor_context patches commission_wiring
    from jasper.active_speaker.declaration.draft import load_design_draft  # lazy: reader boundary is patched by conductor tests
    from jasper.active_speaker.declaration.excitation_limits import (  # lazy: test_correction_crossover_v2_conductor_context patches excitation_safety_plan
        effective_sweep_duration_limit_s,
        resolve_driver_excitation_ceilings,
        resolve_driver_measurement_band_hz,
    )
    from jasper.output.topology_store import load_output_topology  # lazy: test_correction_crossover_v2_conductor_context pins the store lookup

    topology = topology if topology is not None else load_output_topology()
    # A subless passive main has no active crossover, so the gates below — all
    # asking whether an ACTIVE one is commissioned — are not questions about it.
    passive_mains = topology_is_subless_passive_mains(topology)
    draft = None
    preview = None
    if not passive_mains:
        if not status.get("active"):
            raise CrossoverV2Refused(
                "this speaker has no active crossover to measure", code=_BOX_NOT_READY,
            )
        setup = status.get("setup") or {}
        if any(
            isinstance(issue, Mapping)
            and issue.get("code") == BASELINE_TOPOLOGY_CHANGED
            for issue in (setup.get("issues") or ())
        ):
            log_event(
                logger,
                "correction.crossover_v2_baseline_topology_stale",
                level=logging.WARNING,
                code=BASELINE_TOPOLOGY_CHANGED,
            )
        draft = load_design_draft(topology=topology)
        preview = ensure_crossover_preview_ready(draft)
    preset = resolve_commission_preset(topology, preview)
    if preset.way_count not in (1, 2):
        # Remove once the measurement programs support three driver roles (#5396).
        code = (REASON_WALK_LAYOUT_UNSUPPORTED_FOR_PER_DRIVER_PROGRAMS
                if set(preset.drivers) == set(DRIVER_ROLES_BY_WAY[3]) else REASON_SPEAKER_SHAPE_UNSUPPORTED)
        raise CrossoverV2Refused(REASON_REGISTRY[code].message, code=code)
    roles = required_driver_roles(preset.way_count)
    if draft is None:
        draft = load_design_draft(topology=topology)
    safety_profile = draft.get("driver_safety_profile")
    try:
        require_driver_measurement_inputs(safety_profile or {})
    except ExcitationSafetyPlanError as exc:
        code = REASON_PROGRAM_MEASUREMENT_INPUTS_INVALID
        log_event(
            logger, "correction.crossover_v2_measurement_inputs_invalid",
            level=logging.WARNING, gate="session_open", code=code,
            issues=",".join(issue["code"] for issue in (safety_profile or {}).get("issues", [])),
        )
        raise declaration_refusals(safety_profile or {})[0] from exc
    assert isinstance(safety_profile, Mapping)
    targets_raw = status.get("targets")
    drivers = (
        targets_raw.get("drivers") if isinstance(targets_raw, Mapping) else None
    ) or []
    # One entry per PHYSICAL target (``measurement_target_id``), never one per
    # role: a rear woofer is a third target of a two-way speaker, and collapsing
    # it onto its role hides it from the play-door admission map.
    role_targets: dict[str, str] = {}
    outputs: dict[str, dict[str, str]] = {}
    primary_roles: set[str] = set()
    for target in drivers:
        if isinstance(target, Mapping):
            role = str(target.get("role") or "").lower()
            variant = str(target.get("output_variant") or "primary")
            fingerprint = str(target.get("target_fingerprint") or "")
            if role and fingerprint:
                role_targets[measurement_target_id(role, variant)] = fingerprint
                outputs.setdefault(measurement_target_id(role, variant), {})[
                    str(target.get("target_id") or fingerprint)] = fingerprint
                if variant == "primary":
                    primary_roles.add(role)
    if primary_roles != set(roles):
        # The registry copy cannot carry the roles; the journal line can.
        log_event(
            logger,
            "correction.crossover_v2_measurement_targets_missing",
            level=logging.WARNING,
            gate="session_open",
            code=REASON_MEASUREMENT_TARGETS_MISSING,
            declared=",".join(roles),
            found=",".join(sorted(role_targets)),
        )
        raise CrossoverV2Refused(
            REASON_REGISTRY[REASON_MEASUREMENT_TARGETS_MISSING].message,
            code=REASON_MEASUREMENT_TARGETS_MISSING,
        )
    # One role, one set of numbers: the session keeps the last output's (ADR-0477).
    for target_id, role_outputs in outputs.items():
        if len(role_outputs) > 1:
            _require_one_set_of_numbers(safety_profile, target_id, role_outputs)
    roles_bands = []
    caps: dict[str, float] = {}
    bands = {}
    sweep_duration_limits_s: dict[str, float] = {}
    for target_id, fingerprint in role_targets.items():
        try:
            bands[target_id], caps[target_id] = resolve_driver_excitation_ceilings(
                safety_profile, fingerprint,
            )
            sweep_duration_limits_s[target_id] = effective_sweep_duration_limit_s(
                safety_profile, fingerprint,
            )
        except (ExcitationSafetyPlanError, ValueError) as exc:
            raise _cap_refused(target_id, exc) from exc
    measurement_bands: dict[str, tuple[float, float]] = {}
    for channel, role in enumerate(roles):
        # A declared-metadata gap on this optional surface must never refuse a
        # session.
        try:
            measurement_bands[role] = resolve_driver_measurement_band_hz(
                safety_profile, role_targets[role],
            )
        except (ExcitationSafetyPlanError, ValueError):
            pass
        roles_bands.append(RoleBand(role, channel, bands[role]))
    # ``None`` is "this speaker declares no corner", never a corner at zero.
    fc_hz = (
        float(preset.crossover_regions[0].fc_hz)
        if preset.crossover_regions else None
    )
    playback_device, _playback_device_source = resolve_active_playback_device(
        topology
    )
    playback_device = str(playback_device or "")
    if not playback_device:
        raise CrossoverV2Refused(
            "the active output device is not declared; finish speaker setup", code=_BOX_NOT_READY,
        )
    driver_spacing_m = declared_driver_spacing_m(draft)
    return V2ConductorContext(
        preset=preset,
        roles_bands=tuple(roles_bands),
        fc_hz=fc_hz,
        driver_caps_dbfs=caps,
        driver_bands=bands,
        driver_sweep_duration_limits_s=sweep_duration_limits_s,
        role_targets=role_targets,
        safety_profile=safety_profile,
        # ``None`` when undeclared, never a default. A missing parallax correction
        # is SELF-CANCELLING at the mic position (the same excess is baked into
        # MEASURE and VERIFY), so VERIFY passes while the LISTENING POSITION still
        # carries the full error (~23 deg at 2 kHz for 15 cm spacing at 1 m). The
        # correction assumes an on-axis tweeter; it is not a toe-in or
        # vertical-offset model.
        driver_spacing_m=driver_spacing_m,
        driver_spacing_source=driver_spacing_source(draft),
        topology=topology,
        playback_device=playback_device,
        role_channels=measurement_role_channels(preset),
        radiating_diameter_mm_by_target=declared_by_target(draft, "radiating_diameter_mm"),
        measurement_band_hz_by_role=measurement_bands,
    )
