# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from pathlib import Path
from typing import Any, Collection, Mapping

import yaml

from jasper.active_speaker.graph.emit.flat import BASE_CONFIG_PATH, flat_graph_channel_plan
from jasper.active_speaker.graph.names import STARTUP_MUTE_GAIN_DB, output_commission_mute_name as _commission_mute_name
from jasper.active_speaker.graph.output_contract import OutputContract, classify_output_contract
from jasper.active_speaker.graph.predicates import output_hard_muted_and_wired, view_from_yaml_dict
from jasper.active_speaker.graph.proof.active import _active_graph_evidence
from jasper.active_speaker.graph.proof.flat import (
    _flat_graph_allowed, _flat_hard_muted_outputs, _flat_mono_fold_proved, _playback_is_program_bake_pipe,
)
from jasper.active_speaker.graph.proof.loaded_graph import (
    CAMILLA_CLASS_ACTIVE_PARKED, CAMILLA_CLASS_PROGRAM_BAKE, classify_camilla_config_text,
)
from jasper.active_speaker.graph.proof.verdict import (
    GRAPH_APPROVED_ACTIVE_RUNTIME, GRAPH_DRIVER_DOMAIN_BASELINE, GRAPH_PARKED_ALL_MUTED, GRAPH_UNKNOWN, GRAPH_UNSAFE,
    GraphSafety,
)
from jasper.camilla.graph_yaml import load_graph_yaml
from jasper.output.topology import OutputTopology
from jasper.output.topology_store import load_output_topology_strict
from jasper.platform.json_fields import issue as _issue


def _active_graph_allowed(
    text: str,
    topology: OutputTopology,
    contract: OutputContract,
    *,
    config_path: str | None,
    summary: dict[str, Any],
    rear_calibration: Mapping[str, Any] | None,
    excited_target_ids: Collection[str] = (),
) -> GraphSafety:
    evidence = _active_graph_evidence(
        text, contract, summary, rear_calibration,
        excited_target_ids=excited_target_ids,
    )
    allowed = evidence["safe"]
    approved = (
        GRAPH_DRIVER_DOMAIN_BASELINE
        if evidence.get("driver_domain_candidate")
        else GRAPH_APPROVED_ACTIVE_RUNTIME
    )
    return GraphSafety(
        classification=approved if allowed else GRAPH_UNSAFE,
        allowed=allowed,
        config_path=config_path,
        camilla_classification=str(summary.get("classification") or "unknown"),
        playback_device=summary.get("playback_device"),
        playback_channels=summary.get("playback_channels"),
        issues=tuple(evidence["issues"]),
        details={k: v for k, v in evidence.items() if k not in {"issues", "safe"}},
    )


def _required_output_width(contract: OutputContract) -> int:
    indexes = [
        assignment.physical_output_index
        for assignment in contract.assignments
        if assignment.physical_output_index is not None
    ]
    return max(indexes) + 1 if indexes else 0


def _parked_pipeline_is_exhaustive(payload: dict[str, Any], width: int) -> bool:
    """Whether the pipeline is EXACTLY the parked shape: one leading ``Mixer``, then ``width`` ``Filter`` steps, step
    *i* naming exactly channel *i* and its mute filter. A whitelist on the raw pipeline, because ``GraphView``
    keeps only ``Filter`` steps and would not show a ``Mixer``/``Dither``/``Processor`` appended after the mutes.
    """

    if width < 1:
        return False
    raw_steps = payload.get("pipeline")
    if not isinstance(raw_steps, list) or len(raw_steps) != width + 1:
        return False
    head, *tail = raw_steps
    if not isinstance(head, dict) or head.get("type") != "Mixer":
        return False
    for index, step in enumerate(tail):
        if not isinstance(step, dict) or step.get("type") != "Filter":
            return False
        if step.get("channels") != [index]:
            return False
        if step.get("names") != [_commission_mute_name(index)]:
            return False
    return True


def _parked_graph_allowed(
    text: str,
    contract: OutputContract,
    *,
    config_path: str | None,
    summary: dict[str, Any],
) -> GraphSafety:
    """Prove, independently of the emitter, that a PARKED graph is all-muted; no filename or marker is trusted. Four
    facts, all read off the parsed graph:

    1. ``devices.playback.type`` is ``File``: no DAC attached.
    2. The pipeline is **exhaustively** the parked shape (:func:`_parked_pipeline_is_exhaustive`).
    3. Every playback channel's mute is a real hard mute: a ``Gain`` at ``STARTUP_MUTE_GAIN_DB`` with ``mute: true``.
    4. The playback width covers every physical output the topology assigns.

    Fact 2 must be exhaustive, because a later edit could point the graph at a DAC. A check for a mute SOMEWHERE in
    each chain would admit a ``+240 dB`` ``Gain`` as a fourth step or inside a mute step's ``names`` (filters apply in
    order, so a gain after the mute re-amplifies), and an appended ``Dither`` step, which generates signal into a
    muted channel.
    """

    issues: list[dict[str, str]] = []
    try:
        payload = load_graph_yaml(text)
    except (RecursionError, UnicodeError, ValueError, yaml.YAMLError):
        payload = None
    if not isinstance(payload, dict):
        return GraphSafety(
            classification=GRAPH_UNSAFE,
            allowed=False,
            config_path=config_path,
            camilla_classification=str(summary.get("classification") or "unknown"),
            playback_device=summary.get("playback_device"),
            playback_channels=summary.get("playback_channels"),
            issues=(
                _issue(
                    "blocker",
                    "parked_graph_unparseable",
                    "parked active-speaker graph is not a YAML object",
                ),
            ),
        )

    devices = payload.get("devices")
    playback = devices.get("playback") if isinstance(devices, dict) else None
    if not isinstance(playback, dict) or playback.get("type") != "File":
        issues.append(_issue(
            "blocker",
            "parked_graph_sink_not_file",
            "parked graph must write to a File sink, never to a DAC",
        ))

    raw_width = summary.get("playback_channels")
    width = (
        int(raw_width)
        if isinstance(raw_width, int) and not isinstance(raw_width, bool)
        else 0
    )

    if not _parked_pipeline_is_exhaustive(payload, width):
        issues.append(_issue(
            "blocker",
            "parked_graph_pipeline_shape",
            (
                "parked graph pipeline must be exactly one leading Mixer "
                "followed by one mute-only Filter step per output"
            ),
        ))

    required = _required_output_width(contract)
    if width < 1:
        issues.append(_issue(
            "blocker",
            "parked_graph_width_unknown",
            "parked graph does not declare a playback channel count",
        ))
    elif width < required:
        issues.append(_issue(
            "blocker",
            "parked_graph_width_too_narrow",
            (
                f"parked graph drives {width} outputs but the saved topology "
                f"assigns {required}"
            ),
        ))

    view = view_from_yaml_dict(payload)
    unmuted = [
        index
        for index in range(width)
        if not output_hard_muted_and_wired(
            view,
            index,
            mute_name=_commission_mute_name(index),
            mute_gain_db=STARTUP_MUTE_GAIN_DB,
        )
    ]
    if unmuted:
        issues.append(_issue(
            "blocker",
            "parked_graph_output_not_muted",
            (
                "parked graph leaves outputs without a wired hard mute: "
                + ", ".join(str(index) for index in unmuted)
            ),
        ))

    allowed = not issues
    return GraphSafety(
        classification=GRAPH_PARKED_ALL_MUTED if allowed else GRAPH_UNSAFE,
        allowed=allowed,
        config_path=config_path,
        camilla_classification=str(summary.get("classification") or "unknown"),
        playback_device=summary.get("playback_device"),
        playback_channels=summary.get("playback_channels"),
        issues=tuple(issues),
        details={
            "parked": allowed,
            "muted_outputs": width - len(unmuted),
            "required_outputs": required,
        },
    )


def classify_camilla_graph(
    config_path: str | Path | None = None,
    topology: OutputTopology | None = None,
    *,
    text: str | None = None,
    rear_calibration: Mapping[str, Any] | None = None,
    excited_target_ids: Collection[str] = (),
) -> GraphSafety:
    topology = topology or load_output_topology_strict()
    contract = classify_output_contract(topology)
    # Kept APART because the PARKED verdict below is gated on only one: ``topology_issues`` describe the saved speaker
    # LAYOUT, ``graph_issues`` the config TEXT in hand.
    topology_issues: list[dict[str, str]] = list(contract.issues)
    graph_issues: list[dict[str, str]] = []
    path_s = str(config_path) if config_path is not None else None
    if text is None:
        return GraphSafety(
            classification=GRAPH_UNKNOWN,
            allowed=False,
            config_path=path_s,
            issues=tuple(topology_issues) or (
                _issue("blocker", "camilla_graph_missing", "no CamillaDSP graph was provided"),
            ),
        )

    summary = classify_camilla_config_text(text)
    for issue in summary.get("issues", []):
        if isinstance(issue, dict):
            graph_issues.append(_issue(
                str(issue.get("severity") or "blocker"),
                str(issue.get("code") or "camilla_config_issue"),
                str(issue.get("message") or issue.get("code") or "CamillaDSP issue"),
            ))

    camilla_class = str(summary.get("classification") or "unknown")
    path_name = Path(path_s).name if path_s else ""
    is_flat = (
        camilla_class in {
            "jts_outputd_stereo",
            "jts_legacy_stereo",
            "jts_generated_stereo",
            # The camilla#1 program bake is a flat (no-Layer-A) graph too; the File-sink exemption in
            # _flat_graph_allowed clears it regardless of topology.
            CAMILLA_CLASS_PROGRAM_BAKE,
        }
        # A split graph is judged by its text alone, under any file name.
        or (path_name == BASE_CONFIG_PATH.name and camilla_class != "active_startup_candidate")
    )
    if is_flat:
        program_bake_pipe = _playback_is_program_bake_pipe(text)
        # The topology says whether a fold is owed, the text whether it is there.
        required_mono_fold = flat_graph_channel_plan(topology).mono_fold_output
        graph = _flat_graph_allowed(
            contract,
            config_path=path_s,
            summary=summary,
            program_bake_pipe=program_bake_pipe,
            hard_muted_outputs=_flat_hard_muted_outputs(
                text, summary.get("playback_channels")
            ),
            required_mono_fold=required_mono_fold,
            mono_fold_proved=(
                required_mono_fold is not None
                and _flat_mono_fold_proved(text, required_mono_fold)
            ),
        )
    elif camilla_class == "active_startup_candidate":
        graph = _active_graph_allowed(
            text,
            topology,
            contract,
            config_path=path_s,
            summary=summary,
            rear_calibration=rear_calibration,
            excited_target_ids=excited_target_ids,
        )
    elif camilla_class == CAMILLA_CLASS_ACTIVE_PARKED:
        # Judged by the structural all-muted proof alone.
        graph = _parked_graph_allowed(
            text,
            contract,
            config_path=path_s,
            summary=summary,
        )
    else:
        graph = GraphSafety(
            classification=GRAPH_UNKNOWN,
            allowed=False,
            config_path=path_s,
            camilla_classification=camilla_class,
            playback_device=summary.get("playback_device"),
            playback_channels=summary.get("playback_channels"),
            issues=(
                _issue(
                    "blocker",
                    "camilla_graph_unknown_for_runtime_contract",
                    "CamillaDSP graph is not a known flat or active-speaker graph",
                ),
            ),
            details={"volume_limit_ok": bool(summary.get("volume_limit_ok"))},
        )

    issues = topology_issues + graph_issues
    if issues:
        # A PROVED-PARKED graph is refused only by its OWN blockers. Every other graph drives the DAC, and against a
        # half-assigned topology it can send the wrong band to a tweeter. The parked graph cannot:
        # `_parked_graph_allowed` just proved its bytes, and no topology blocker can falsify that, so refusing on one
        # would only stop the box from parking. `topology_issues` are reported either way.
        #
        # The pipeline exactness plus the hard mutes carry this, NOT the File sink alone: a File sink can feed
        # outputd's pipe, and outputd drives the DAC. Keyed on the VERDICT, so a graph that merely CLAIMS the parked
        # marker gets no exemption.
        parked_proof_holds = graph.classification == GRAPH_PARKED_ALL_MUTED
        gating = graph_issues if parked_proof_holds else issues
        return GraphSafety(
            classification=graph.classification,
            allowed=graph.allowed and not gating,
            config_path=graph.config_path,
            camilla_classification=graph.camilla_classification,
            playback_device=graph.playback_device,
            playback_channels=graph.playback_channels,
            issues=tuple(issues) + graph.issues,
            details=graph.details,
        )
    return graph


def _unsafe_boundary(code: str, message: str) -> GraphSafety:
    return GraphSafety(
        classification=GRAPH_UNSAFE,
        allowed=False,
        issues=(_issue("blocker", code, message),),
    )
