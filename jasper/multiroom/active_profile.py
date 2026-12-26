# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Relocate the accepted speaker graph onto the grouping input."""

from dataclasses import replace
from pathlib import Path
from typing import Any, Callable

import yaml

from jasper.active_speaker.tune import applied as baseline_profile
from jasper.active_speaker.declaration import draft as design_draft
from jasper.active_speaker.graph.output_contract import ACTIVE_DRIVER_DOMAIN_SOURCE
from jasper.active_speaker.declaration.preset import ActiveSpeakerConfigError
from jasper.camilla.graph_yaml import load_graph_yaml
from jasper.platform.atomic_io import atomic_write_text
from jasper.camilla.config_contract import DRIVER_DOMAIN_PAIR_TRIM_FILTER
from jasper.camilla.emit import CHANNEL_SELECT_MIXER, emit_channel_select_mixer
from jasper.camilla.apply import CamillaConfigValidationResult, validate_camilla_config
from jasper.output.topology import OutputTopology

from jasper.route.grouping_ring import GROUPING_RING_FORMAT, GROUPING_RING_PCM


def build_grouped_profile(
    topology: OutputTopology, *, state_path: str, config_path: str,
    program_channel: str, trim_db: float,
    validate: Callable[[str | Path], CamillaConfigValidationResult] | None = None,
) -> dict[str, Any]:
    applied = baseline_profile.load_applied_baseline_profile_state()
    from jasper.active_speaker.tune.bank import CandidateBankRefusal  # lazy: candidate lookup boundary
    from jasper.active_speaker.tune.base import candidate_from_applied_profile, candidate_from_design_draft  # lazy: applied candidate bank
    from jasper.active_speaker.tune.compile import compile_tuning_graph, load_tuning_declaration  # lazy: active graph compilation

    issues: list[dict[str, str]] = []
    result: dict[str, Any] = {
        "status": "blocked", "permissions": {"may_apply": False}, "issues": issues,
        "recomposition_snapshot": (applied or {}).get("recomposition_snapshot"),
    }
    if applied is None and baseline_profile.applied_record_unreadable():
        issues.append({"severity": "blocker", "code": "grouping_applied_record_unreadable",
                       "message": "The applied tune's record cannot be read. Apply a tune again."})
        return result
    try:
        declaration = load_tuning_declaration(topology)
        # Each later proof of this graph reads its rear stage from the applied record alone, so a pair with no
        # applied tune keeps the rear muted (ADR-0509).
        candidate = (candidate_from_applied_profile(topology, applied) if applied is not None
                     else replace(candidate_from_design_draft(topology, design_draft.load_design_draft(topology=topology)),
                                  rear_calibration={}))
        text = compile_tuning_graph(declaration, candidate=candidate)
    except ActiveSpeakerConfigError:
        raise
    except (CandidateBankRefusal, OSError, ValueError) as exc:
        issues.append({"severity": "blocker", "code": getattr(exc, "code", "grouping_applied_compile_failed"), "message": str(exc)})
        return result
    graph = load_graph_yaml(text)
    # The current driver-domain verifier admits only channel selection and pair
    # trim before the split. Never drop a saved blend or boost allowance to fit
    # that contract; remove this refusal when it can prove those stages too.
    prefix = []
    for step in graph["pipeline"]:
        if step["type"] == "Mixer":
            break
        prefix.extend(step.get("names", []))
    headroom = graph["filters"]["active_baseline_headroom"]["parameters"]["gain"]
    if prefix != ["active_baseline_headroom"] or headroom != 0.0:
        issues.append({
            "severity": "blocker",
            "code": "grouping_applied_prefix_unsupported",
            "message": "The saved tune needs a blend or headroom stage that pairing cannot preserve yet.",
        })
        return result

    graph["devices"]["capture"].update(
        device=GROUPING_RING_PCM, format=GROUPING_RING_FORMAT,
    )
    graph["filters"].pop("active_baseline_headroom")
    graph["filters"][DRIVER_DOMAIN_PAIR_TRIM_FILTER] = {
        "type": "Gain",
        "parameters": {"gain": min(0.0, float(trim_db)), "inverted": False, "mute": False},
    }
    graph["mixers"].update(load_graph_yaml(emit_channel_select_mixer(program_channel)))
    graph["pipeline"][:1] = [
        {"type": "Mixer", "name": CHANNEL_SELECT_MIXER},
        {"type": "Filter", "channels": [0, 1], "names": [DRIVER_DOMAIN_PAIR_TRIM_FILTER]},
    ]
    atomic_write_text(
        Path(config_path),
        f"# Source: {ACTIVE_DRIVER_DOMAIN_SOURCE}\n# program_channel={program_channel}\n"
        f"# pair_trim_db={max(0.0, -float(trim_db)):.3f}\n" + yaml.safe_dump(graph, sort_keys=False),
        mode=0o640,
    )
    validation = (validate or validate_camilla_config)(config_path)
    if validation.status == "valid":
        result["status"] = "ready_to_apply"
        result["permissions"]["may_apply"] = True
    else:
        issues.append({
            "severity": "blocker", "code": "grouping_applied_config_invalid",
            "message": "CamillaDSP refused the paired speaker configuration.",
        })
    return result
