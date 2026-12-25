# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Product-level active-speaker setup readiness.

This is the single, household-facing contract for whether an active speaker is
ready for normal output controls and grouping. Lower-level modules still own
their detailed graph/proof work; this module composes their durable artifacts
into the answer that UI, control, and multiroom gates consume.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any, Mapping

from jasper.platform.json_fields import as_mapping, utc_now_iso
from jasper.output.topology import OutputTopologyError, crossover_speaker_groups
from jasper.output.topology_store import load_output_topology, load_output_topology_strict
from jasper.grouping.config import is_active_member, load_config

from .candidate_bank import load_applied_candidate
from .environment import read_camilla_statefile_config_path
from .graph_evidence import active_layer_a_fingerprint, active_layer_a_projection
from .measurement import active_driver_targets
from .profile import ActiveSpeakerConfigError
from .setup_readiness import readiness_snapshot


# ``ActiveSpeakerConfigError`` is named even though it subclasses ``ValueError``:
# a graph naming a forbidden playback lane makes the emitter refuse, and this
# surface is household-facing, so an indeterminate input must return the
# ``unavailable`` snapshot rather than a traceback. Naming the class keeps that
# legible at the one site where narrowing this tuple would reopen it.
_READINESS_DERIVATION_ERRORS = (
    OSError,
    RuntimeError,
    TypeError,
    ValueError,
    ActiveSpeakerConfigError,
    KeyError,
)
_PROGRAM_BAKE_SOURCE = (
    "jasper.active_speaker.camilla_yaml.emit_active_speaker_program_bake_config"
)


def _grouped_active_runtime() -> bool:
    """Fresh Active-owned scope fact for both bonded leaders and followers."""

    return is_active_member(load_config())


def active_config_path_from_statefile(
    path: str | Path | None = None,
) -> str:
    """Best-effort active CamillaDSP config path from the outputd statefile.

    Delegates to the canonical ``JASPER_CAMILLA_STATEFILE`` reader,
    :func:`jasper.active_speaker.environment.read_camilla_statefile_config_path`.
    ``""`` (not ``None``) on an unreadable or empty statefile.
    """

    return read_camilla_statefile_config_path(path) or ""


_LAYER_A_DIFFERENCE_LIMIT = 6


def _layer_a_filter_fields(config_text: str) -> dict[str, Any]:
    """Flatten one graph's Layer-A filters to ``<filter>.<parameter>`` values."""

    filters = active_layer_a_projection(config_text).get("filters")
    fields: dict[str, Any] = {}
    for name, definition in (
        filters.items() if isinstance(filters, Mapping) else ()
    ):
        body = as_mapping(definition)
        fields[f"{name}.type"] = body.get("type")
        for key, value in as_mapping(body.get("parameters")).items():
            fields[f"{name}.{key}"] = value
    return fields


def _layer_a_differences(
    expected_yaml: str, loaded_yaml: str,
) -> list[dict[str, str]]:
    """Name the Layer-A filter parameters two graphs disagree on, with values.

    The fingerprint pair says THAT the loaded driver-domain graph is not the one
    the applied profile names; an operator acts on WHICH value moved. Bounded,
    so an emitter-wide respelling cannot turn one disclosure into a wall, and
    partial by construction: a graph differing only in routing, mixers or
    devices yields no entries and the fingerprints stand alone.
    """

    expected = _layer_a_filter_fields(expected_yaml)
    loaded = _layer_a_filter_fields(loaded_yaml)
    return [
        {
            "field": field,
            "expected": repr(expected.get(field)),
            "loaded": repr(loaded.get(field)),
        }
        for field in sorted(set(expected) | set(loaded))
        if expected.get(field) != loaded.get(field)
    ][:_LAYER_A_DIFFERENCE_LIMIT]


def _applied_layer_a_binding(
    topology: Any,
    *,
    applied_profile: Mapping[str, Any] | None,
    active_config_path: str | None,
    active_config_text: str | None,
) -> dict[str, Any]:
    """Compare the compiled applied candidate with the loaded graph."""

    from jasper.camilla.config_contract import parse_camilla_devices_config  # lazy: binding reads the loaded graph
    from .candidate_bank import CandidateBankRefusal  # lazy: candidate lookup boundary
    from .candidate_parts import candidate_from_applied_profile  # lazy: baseline readers import setup status
    from .measurement_emit import compile_tuning_graph, load_tuning_declaration  # lazy: graph compilation imports NumPy
    from jasper.sound.settings import saved_sound_layers  # lazy: household EQ imports NumPy

    def _payload(
        status: str,
        expected: str | None = None,
        loaded: str | None = None,
        differences: list[dict[str, str]] | None = None,
    ) -> dict[str, Any]:
        return {
            "status": status,
            "matches": status == "current",
            "expected_fingerprint": expected,
            "loaded_fingerprint": loaded,
            "differences": differences or [],
        }

    if not isinstance(applied_profile, Mapping) or (
        active_config_text is None and not active_config_path
    ):
        return _payload("unverifiable")
    try:
        loaded_yaml = (
            active_config_text
            if active_config_text is not None
            else Path(str(active_config_path)).read_text(encoding="utf-8")
        )
        # A bonded active leader's primary Camilla instance carries only the
        # program-domain bake; its driver-domain Layer A lives on the crossover
        # instance. The solo v1 fingerprint cannot bind that distributed graph,
        # so Active emits an explicit unsupported decision instead of a
        # misleading crossover-reapply mismatch.
        if (
            _grouped_active_runtime()
            or f"Source: {_PROGRAM_BAKE_SOURCE}" in loaded_yaml
        ):
            return _payload("distributed_active_unsupported")
        playback_device = parse_camilla_devices_config(loaded_yaml)["playback_device"]
        declaration = load_tuning_declaration(topology, playback_device=playback_device)
        candidate = candidate_from_applied_profile(topology, applied_profile,
            find_candidate=lambda fingerprint: load_applied_candidate(fingerprint, applied_profile=applied_profile))
        preference_filters, trim_db = saved_sound_layers()
        expected_yaml = compile_tuning_graph(declaration, candidate=candidate,
            preference_filters=preference_filters, output_trim_db=trim_db)
        expected = active_layer_a_fingerprint(expected_yaml)
        loaded = active_layer_a_fingerprint(loaded_yaml)
        matches = expected == loaded
        differences = (
            [] if matches else _layer_a_differences(expected_yaml, loaded_yaml)
        )
    except (*_READINESS_DERIVATION_ERRORS, CandidateBankRefusal):
        return _payload("unverifiable")
    return _payload("current" if matches else "mismatch", expected, loaded, differences)


def read_active_speaker_setup_status(
    *,
    active_config_path: str | None = None,
    include_diagnostics: bool = True,
) -> dict[str, Any]:
    """Read output permission, then optionally bind the loaded graph to the applied tune.

    The binding compiles the applied tune, so only the doctor asks for it; it
    cannot change the permission.
    """
    topology = None
    applied_profile = None
    read_error = None
    try:
        topology = load_output_topology_strict()
    except OutputTopologyError as exc:
        read_error = str(exc)
    if topology is not None and crossover_speaker_groups(topology):
        from .baseline_profile import load_applied_baseline_profile_state  # lazy: passive speakers skip baseline imports

        if active_config_path is None:
            active_config_path = active_config_path_from_statefile()
        try:
            applied_profile = load_applied_baseline_profile_state()
        except _READINESS_DERIVATION_ERRORS as exc:
            read_error = type(exc).__name__
    status = readiness_snapshot(
        topology, applied_profile=applied_profile,
        active_config_path=active_config_path, read_error=read_error,
    )
    if include_diagnostics and status["protected_profile"] is not None:
        status["protected_profile"]["layer_a_binding"] = _applied_layer_a_binding(
            topology, applied_profile=applied_profile,
            active_config_path=active_config_path, active_config_text=None,
        )
    return status


def conductor_status() -> dict[str, Any]:
    """The live status
    :func:`~jasper.active_speaker.crossover_v2.conductor_context.resolve_conductor_context`
    reads.

    Its three keys — ``targets``, ``setup`` and ``active`` — derived once here,
    so the wizard's page payload
    (``jasper.web.correction_crossover_backend.status_payload``, which extends
    this) and a CLI door cannot disagree about whether a box may be measured.

    ``active`` counts the crossover groups, never the driver targets: a subless
    ``full_range_passive`` speaker carries a driver target too.
    """
    topology = load_output_topology()
    return {
        "ok": True,
        "generated_at": utc_now_iso(),
        "topology": {"topology_id": topology.topology_id, "status": topology.status},
        "targets": {"drivers": active_driver_targets(topology)},
        "active": bool(crossover_speaker_groups(topology)),
        "setup": read_active_speaker_setup_status(include_diagnostics=False),
    }
