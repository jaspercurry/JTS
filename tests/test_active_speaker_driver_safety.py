# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from copy import deepcopy
from functools import partial
import json
from pathlib import Path
import re

import pytest

from jasper.platform.json_fields import CodedFieldError
from jasper.active_speaker.design_draft import (
    build_design_draft,
    design_draft_view,
    normalise_driver_research,
    load_design_draft,
    normalise_manual_settings,
    save_design_draft,
)
from jasper.active_speaker.driver_safety import (
    DRIVER_RESEARCH_KIND,
    DRIVER_SAFETY_PROFILE_KIND,
    DriverSafetyProfileError,
    build_driver_research_context,
    compute_driver_safety_profile,
    driver_research_targets,
)
from jasper.active_speaker.driver_safety_prompt import build_driver_research_prompt
from jasper.active_speaker.driver_protection import (
    LOW_LIMIT_PLAUSIBILITY_FACTOR,
    driver_low_limit_plausibility_band_hz,
)
from jasper.active_speaker.excitation_safety_plan import (
    ExcitationSafetyPlanError,
    ExcitationSafetyPlanRefusal,
    driver_excitation_limits,
    resolve_driver_excitation_ceilings,
)
from jasper.active_speaker.measurement import active_driver_targets
from jasper.active_speaker.measurement_emit import load_tuning_declaration, MeasurementGraphRefused
from jasper.active_speaker.test_signal_plan import DEFAULT_DRIVER_SWEEP_DURATION_S, DRIVER_SWEEP_DURATIONS_S
from jasper.output.topology import OutputTopology
from tests.active_speaker_fixtures import mono_output_topology


_RETIRED_CABINET_FIELDS = {
    "radiator_count": 2, "baffle_width_mm": 210, "lf_reconstruction_capability": "refused_geometry_incomplete",
}
_RETIRED_ROW_FIELDS = {
    "do_not_test_below_hz": 1200, "unknowns": ["thermal limit not published"],
    "field_provenance": {"cabinet": {"confidence": "low", "basis": "estimated", "sources": []}},
}


def _operator_inputs() -> dict[str, str]:
    return {
        "woofer": "Example W6",
        "tweeter": "Example T1",
        "notes": "Sealed bench cabinet",
    }


def _manual_settings() -> dict:
    raw = {
        "drivers": [
            {
                "target_id": "mono:woofer",
                "role": "woofer",
                "model": "Example W6",
                "hard_excitation_band_hz": [25, 5000],
                "required_protection_filters": [
                    {
                        "kind": "lowpass",
                        "cutoff_hz": 3000,
                        "minimum_slope_db_per_octave": 24,
                    }
                ],
                "measurement_band_hz": [35, 4500],
                "level_duration_limits": {
                    "max_effective_peak_dbfs": -24,
                    "max_sweep_duration_s": 4,
                },
                "cabinet": {"enclosure_kind": "sealed"},
            },
            {
                "target_id": "mono:tweeter",
                "role": "tweeter",
                "model": "Example T1",
                "hard_excitation_band_hz": [5000, 22000],
                "recommended_highpass_hz": 5000,
                "recommended_highpass_slope_db_per_octave": 24,
                "measurement_band_hz": [5000, 20000],
                "level_duration_limits": {
                    "max_effective_peak_dbfs": -65,
                    "max_sweep_duration_s": 3,
                },
                "cabinet": {"enclosure_kind": "sealed"},
            },
        ],
        "crossover_candidates": [],
    }
    normalised = normalise_manual_settings(raw)
    assert normalised is not None
    return normalised


def _research_result(request: dict) -> dict:
    drivers = []
    for target in request["targets"]:
        role = target["role"]
        if role == "woofer":
            safety = {
                "hard_excitation_band_hz": [25, 5000],
                "required_protection_filters": [
                    {
                        "kind": "lowpass",
                        "cutoff_hz": 3000,
                        "minimum_slope_db_per_octave": 24,
                    }
                ],
                "measurement_band_hz": [35, 4500],
                "level_duration_limits": {
                    "max_effective_peak_dbfs": -24,
                    "max_sweep_duration_s": 4,
                },
                "cabinet": {"enclosure_kind": "sealed"},
            }
        else:
            safety = {
                "hard_excitation_band_hz": [5000, 22000],
                "recommended_highpass_hz": 5000,
                "recommended_highpass_slope_db_per_octave": 24,
                "measurement_band_hz": [5000, 20000],
                "level_duration_limits": {
                    "max_effective_peak_dbfs": -65,
                    "max_sweep_duration_s": 3,
                },
                "cabinet": {"enclosure_kind": "sealed"},
            }
        drivers.append(
            {
                "target_id": target["target_id"],
                "role": role,
                "model": target["manufacturer_and_model"],
                **safety,
                "sources": [f"https://example.test/{role}"],
            }
        )
    return {
        "artifact_schema_version": 2,
        "kind": DRIVER_RESEARCH_KIND,
        "drivers": drivers,
        "crossover_candidates": [],
    }


def _stereo_topology() -> OutputTopology:
    raw = mono_output_topology(card_id=None).to_dict()
    raw["topology_id"] = "bench_stereo"
    raw["name"] = "Bench stereo pair"
    raw["speaker_groups"] = [
        {
            "id": group_id,
            "label": f"{group_id.title()} cabinet",
            "kind": group_id,
            "mode": "active_2_way",
            "channels": [
                {
                    "role": "woofer",
                    "physical_output_index": output_base,
                    "identity_verified": True,
                },
                {
                    "role": "tweeter",
                    "physical_output_index": output_base + 1,
                    "identity_verified": True,
                    "startup_muted": True,
                    "protection_required": True,
                },
            ],
        }
        for group_id, output_base in (("left", 0), ("right", 2))
    ]
    raw["routing"] = {
        "main_left_group_id": "left",
        "main_right_group_id": "right",
    }
    return OutputTopology.from_mapping(raw)


def _topology_with_tweeter_style(style: str) -> OutputTopology:
    raw = mono_output_topology(card_id=None).to_dict()
    raw["speaker_groups"][0]["channels"][1]["driver_style"] = style
    return OutputTopology.from_mapping(raw)


def _stereo_manual_settings() -> dict:
    mono = _manual_settings()
    drivers = []
    for group_id in ("left", "right"):
        for original in mono["drivers"]:
            driver = deepcopy(original)
            driver["target_id"] = f"{group_id}:{driver['role']}"
            driver["model"] = f"{group_id.title()} {driver['model']}"
            driver.pop("source", None)
            drivers.append(driver)
    normalised = normalise_manual_settings(
        {"drivers": drivers, "crossover_candidates": []}
    )
    assert normalised is not None
    return normalised


def _stereo_operator_inputs() -> dict:
    return {
        "target_models": {
            "left:woofer": "Left Example W6",
            "left:tweeter": "Left Example T1",
            "right:woofer": "Right Example W6",
            "right:tweeter": "Right Example T1",
        }
    }


def _prompt_targets_block(prompt: str) -> str:
    """Return the compact request projection the prompt embeds."""

    head, _, rest = prompt.partition("\nTARGETS\n")
    assert head, "prompt has no TARGETS section"
    block, _, _ = rest.partition("\n\nACCURACY\n")
    assert block, "prompt TARGETS section is not followed by ACCURACY"
    return block


def _prompt_result_shape(prompt: str) -> str:
    """Return the fenced result-shape template the assistant must fill in."""

    _, _, rest = prompt.partition("\nRESULT SHAPE\n```json\n")
    assert rest, "prompt has no fenced RESULT SHAPE block"
    block, _, _ = rest.partition("\n```\n")
    assert block, "prompt RESULT SHAPE fence is unterminated"
    return block


@pytest.mark.parametrize("role", [*DRIVER_SWEEP_DURATIONS_S, "full_range"])
def test_prompt_recommends_the_roles_protocol_sweep_ceiling(role) -> None:
    request = build_driver_research_context(
        mono_output_topology(card_id=None), _operator_inputs(),
    )
    request["targets"] = [{**request["targets"][0], "role": role}]
    prompt = build_driver_research_prompt(request)
    ceilings = {name: float(seconds) for name, seconds in re.findall(r"(\w+) (\d+(?:\.\d+)?) s", prompt)}
    expected = DRIVER_SWEEP_DURATIONS_S.get(role, DEFAULT_DRIVER_SWEEP_DURATION_S)
    assert ceilings[role if role in DRIVER_SWEEP_DURATIONS_S else "roles"] == expected
    example = json.loads(_prompt_result_shape(prompt))["drivers"][0]
    assert example["level_duration_limits"] == {"max_sweep_duration_s": expected}


def test_prompt_contains_drivers_and_build_notes_without_typed_limits() -> None:
    topology = mono_output_topology(card_id=None)
    manual = _manual_settings()
    manual["drivers"][0]["hard_excitation_band_hz"] = [137, 17439]
    draft = build_design_draft(
        topology, operator_inputs=_operator_inputs(), manual_settings=manual,
    )
    context = build_driver_research_context(topology, draft["operator_inputs"])
    prompt = build_driver_research_prompt(context)
    assert "137" not in prompt
    assert "17439" not in prompt
    assert "fingerprint" not in prompt
    assert "operator_declared_context" not in prompt
    assert json.loads(_prompt_targets_block(prompt)) == context
    assert context["build_notes"] == _operator_inputs()["notes"]
    assert [target["target_id"] for target in context["targets"]] == [
        "mono:woofer", "mono:tweeter",
    ]


def test_prompt_demands_one_fenced_json_object_and_exact_driver_count() -> None:
    """The paste box parses JSON, so the ask is one fenced object and nothing
    else — and one drivers[] entry per physical target, counted for THIS
    topology rather than left to the model to infer from an example."""

    two_way = mono_output_topology(card_id=None)
    prompt = build_driver_research_prompt(
        build_driver_research_context(two_way, _operator_inputs())
    )

    assert "exactly one ```json fenced code block" in prompt
    assert "No text before the fence, no text after it." in prompt
    assert "Begin the ```json block now." in prompt
    assert "nothing after the closing fence" in prompt
    assert "Do not ask clarifying questions" in prompt
    # The pasted-back position-340 failures were junk after a value (a unit
    # suffix or a trailing comment), which the old prompt never forbade.
    assert "All numbers are bare JSON numbers. No units, no comments, no text after a value." in prompt
    assert "Return exactly 2 entries in drivers[]" in prompt

    one_target = mono_output_topology(mode="full_range_passive", card_id=None)
    single = build_driver_research_prompt(
        build_driver_research_context(
            one_target,
            {"full_range": "Example FR8", "target_models": {"mono:full_range": "Example FR8"}},
        )
    )
    assert "Return exactly 1 entry in drivers[]" in single


def test_prompt_projects_driver_identity_installation_and_build_notes() -> None:
    context = build_driver_research_context(
        mono_output_topology(card_id=None), _operator_inputs(),
    )
    projection = json.loads(_prompt_targets_block(build_driver_research_prompt(context)))
    assert set(projection) == {"targets", "build_notes"}
    assert all(set(target) == {
        "target_id", "role", "manufacturer_and_model", "driver_style", "installation",
    } for target in projection["targets"])


def test_prompt_states_the_crossover_vocabulary_the_saver_accepts() -> None:
    """The ask and the refusal read the same sets."""
    from jasper.active_speaker.declaration_vocabulary import (
        supported_declaration_filter_types,
        supported_declaration_slopes_db_per_octave,
    )

    prompt = build_driver_research_prompt(
        build_driver_research_context(
            mono_output_topology(card_id=None), _operator_inputs()
        )
    )

    filters = ", ".join(supported_declaration_filter_types())
    slopes = ", ".join(
        f"{slope:g}" for slope in supported_declaration_slopes_db_per_octave()
    )
    assert f"crossover_candidates[].filter_type is one of: {filters}." in prompt
    assert (
        f"crossover_candidates[].slope_db_per_octave is one of: {slopes}." in prompt
    )
    # The neighbouring order-to-slope instruction teaches 18 dB/octave for a
    # DIFFERENT key (a datasheet's protection-slope condition). The new line
    # must say which question it answers, or it reads as a contradiction.
    assert "recommended_highpass_slope_db_per_octave above" in prompt


def test_prompt_asks_only_for_fields_with_a_consumer() -> None:
    """The ask is a strict subset of what the parser accepts."""

    topology = mono_output_topology(card_id=None)
    prompt = build_driver_research_prompt(
        build_driver_research_context(topology, _operator_inputs())
    )
    result_shape = _prompt_result_shape(prompt)

    for dropped in (
        "recommended_lowpass_hz",
        "gain_offset_db",
        # #2872: deleted; a reply that still carries it is refused (#2902).
        "horn_coverage_deg",
        *_RETIRED_ROW_FIELDS,
        *_RETIRED_CABINET_FIELDS,
        # The operator declares the enclosure; a researched one is not read.
        '"cabinet"',
    ):
        assert dropped not in prompt
    # "manufacturer_and_model" is the request-side key and stays; the standalone
    # result-side "manufacturer" field is what was dropped.
    assert '"manufacturer"' not in prompt
    assert '"manufacturer_and_model"' in prompt

    for kept in (
        "nominal_impedance_ohm",
        "sensitivity_db_2v83_1m",
        "usable_frequency_range_hz",
        "recommended_highpass_hz",
        # #2603: the owner's slope condition, asked separately because that is
        # how manufacturers publish it -- a footnote to the frequency, and not
        # universal.
        "recommended_highpass_slope_db_per_octave",
        "hard_excitation_band_hz",
        "measurement_band_hz",
        "level_duration_limits",
        "driver_class",
        "radiating_diameter_mm",
        "notes",
        "sources",
    ):
        assert f'"{kept}"' in result_shape
    assert "max_sweep_duration_s" in result_shape
    # `max_effective_peak_dbfs` is deliberately NOT in the result shape. It is
    # the one datasheet fact in that object, and the template's own number was
    # the class default -- so the shape taught the assistant to send a figure
    # this file had injected, which everything downstream then read as a
    # declaration (owner ruling, 2026-08-23). It is still ACCEPTED, and the
    # prose above the shape still asks for it where a maker publishes one.
    assert "max_effective_peak_dbfs" not in result_shape
    assert "max_effective_peak_dbfs is the one key" in prompt
    for candidate_key in (
        "between_roles",
        "frequency_hz",
        "filter_type",
        "slope_db_per_octave",
        "confidence",
        "rationale",
        "warnings",
    ):
        assert f'"{candidate_key}"' in result_shape


def test_passive_full_range_component_has_research_only_physical_target() -> None:
    topology = mono_output_topology(
        mode="full_range_passive",
        with_subwoofer=True,
        card_id=None,
    )
    operator_inputs = {
        "full_range": "Example FR8",
        "target_models": {"mono:full_range": "Example FR8"},
    }
    manual_settings = {
        "drivers": [
            {
                "target_id": "mono:full_range",
                "role": "full_range",
                "model": "Example FR8",
                "cabinet": {"enclosure_kind": "sealed"},
            }
        ],
        "crossover_candidates": [],
    }

    # Measurement remains active-only; research gets its own passive component
    # target rather than broadening the commissioning contract.
    assert active_driver_targets(topology) == []
    targets = driver_research_targets(topology)
    assert [target["target_id"] for target in targets] == ["mono:full_range"]
    assert all(target["role"] != "subwoofer" for target in targets)
    assert targets[0]["speaker_group_mode"] == "full_range_passive"
    assert len(targets[0]["target_fingerprint"]) == 64

    request = build_driver_research_context(
        topology,
        operator_inputs,
    )
    prompt = build_driver_research_prompt(request)
    assert [target["target_id"] for target in request["targets"]] == [
        "mono:full_range"
    ]
    assert request["targets"][0]["manufacturer_and_model"] == "Example FR8"
    assert "Example FR8" in prompt

    draft = build_design_draft(
        topology,
        operator_inputs=operator_inputs,
        manual_settings=manual_settings,
    )
    assert draft["summary"]["manual_driver_count"] == 1
    assert draft["summary"]["missing_driver_info_target_ids"] == []


def test_prompt_asks_for_driver_class_and_geometry_but_never_pad() -> None:
    """#1665: driver_class/radiating_diameter_mm are AI-researchable and must
    appear in the result-shape JSON; pad is operator-only and must never be
    prompted for."""
    topology = mono_output_topology(card_id=None)
    request = build_driver_research_context(topology, _operator_inputs())
    prompt = build_driver_research_prompt(request)
    result_shape = _prompt_result_shape(prompt)

    assert '"driver_class"' in result_shape
    assert '"radiating_diameter_mm"' in result_shape
    assert "compression_horn" in result_shape
    # Never prompted: pad is an operator-only fact (they wired the resistors),
    # never something research can discover.
    assert '"pad"' not in result_shape
    assert "in-line" not in prompt.lower()
    assert "l-pad" not in prompt.lower()


def test_dropped_ask_fields_are_still_accepted_and_normalised() -> None:
    """The ask shrank; acceptance did not."""

    topology = mono_output_topology(card_id=None)
    request = build_driver_research_context(
        topology,
        _operator_inputs(),
    )
    research = _research_result(request)
    verbose = {
        "manufacturer": "Example Acoustics",
        "recommended_lowpass_hz": 3000,
        "gain_offset_db": -6,
        "gain_offset_db_provenance": "research_estimate",
    }
    for driver in research["drivers"]:
        driver.update(verbose)
    manual_settings = _manual_settings()
    for driver in manual_settings["drivers"]:
        driver.update({k: v for k, v in verbose.items() if k != "manufacturer"})

    draft = build_design_draft(
        topology,
        driver_research=research,
        manual_settings=manual_settings,
        operator_inputs=_operator_inputs(),
    )

    for driver in draft["driver_research"]["drivers"]:
        assert driver["manufacturer"] == "Example Acoustics"
        assert driver["recommended_lowpass_hz"] == 3000.0
        assert driver["gain_offset_db"] == -6.0
        assert driver["gain_offset_db_provenance"] == "research_estimate"


def test_a_declaration_that_holds_retired_fields_is_read_as_if_it_did_not() -> None:
    """Drafts on speakers and replies to older prompts hold them; the save and the load drop them."""
    topology = mono_output_topology(card_id=None)
    manual = _manual_settings()
    research = _research_result(build_driver_research_context(topology, _operator_inputs()))
    draft = build_design_draft(topology, driver_research=research, manual_settings=manual,
                               operator_inputs=_operator_inputs(), created_at="2026-07-13T12:00:00Z")
    old_manual, old_research = deepcopy(manual), deepcopy(research)
    for driver in (*old_manual["drivers"], *old_research["drivers"]):
        driver.update(_RETIRED_ROW_FIELDS)
        driver["cabinet"].update(_RETIRED_CABINET_FIELDS)

    assert build_design_draft(topology, driver_research=old_research, manual_settings=old_manual,
                              operator_inputs=_operator_inputs(), created_at="2026-07-13T12:00:00Z") == draft
    stored = design_draft_view({**draft, "driver_research": old_research, "manual_settings": old_manual})
    assert stored["driver_safety_profile"] == design_draft_view(draft)["driver_safety_profile"]


def test_pasted_reply_and_edited_visible_value_both_survive_save(tmp_path: Path) -> None:
    topology = mono_output_topology(card_id=None)
    research = _research_result(build_driver_research_context(topology, _operator_inputs()))
    research["drivers"][1]["recommended_highpass_hz"] = 3000
    manual = _manual_settings()
    manual["drivers"][1]["recommended_highpass_hz"] = 3500
    draft = save_design_draft(
        topology, driver_research=research, manual_settings=manual,
        operator_inputs=_operator_inputs(), path=tmp_path / "draft.json",
    )
    assert draft["driver_research"]["drivers"][1]["recommended_highpass_hz"] == 3000
    assert draft["manual_settings"]["drivers"][1]["recommended_highpass_hz"] == 3500
    assert load_design_draft(tmp_path / "draft.json") == draft


def test_computed_profile_uses_visible_values() -> None:
    topology = mono_output_topology(card_id=None)
    request = build_driver_research_context(
        topology,
        _operator_inputs(),
    )
    research = _research_result(request)

    draft = build_design_draft(
        topology,
        driver_research=research,
        manual_settings=_manual_settings(),
        operator_inputs=_operator_inputs(),
        created_at="2026-07-13T12:00:00Z",
    )

    profile = design_draft_view(draft)["driver_safety_profile"]
    assert profile["kind"] == DRIVER_SAFETY_PROFILE_KIND
    assert not any(i["severity"] == "blocker" for i in profile["issues"])
    assert profile["authority"] == "operator_visible_values"
    assert profile["targets"][1]["hard_excitation_band_hz"] == [5000.0, 22000.0]


def test_missing_floor_and_duration_are_computed_issues() -> None:
    topology = mono_output_topology(card_id=None)
    manual = _manual_settings()
    manual["drivers"][1].pop("recommended_highpass_hz")
    manual["drivers"][1].pop("recommended_highpass_slope_db_per_octave")

    saved = compute_driver_safety_profile(
        topology,
        manual_settings=manual,
        driver_research=None,
    )
    assert any(i["severity"] == "blocker" for i in saved["issues"])
    assert any(
        "required_highpass_missing" in issue["code"] for issue in saved["issues"]
    )

    missing_duration = _manual_settings()
    missing_duration["drivers"][0]["level_duration_limits"].pop("max_sweep_duration_s")
    partial = compute_driver_safety_profile(
        topology,
        manual_settings=missing_duration,
        driver_research=None,
    )
    assert any(i["severity"] == "blocker" for i in partial["issues"])
    assert any(
        "max_sweep_duration_s_missing" in issue["code"] for issue in partial["issues"]
    )

@pytest.mark.parametrize("patch,code", [
    ({"artifact_schema_version": True}, "research_version_unsupported"),
    ({"kind": "other"}, "invalid_design_draft"),
    ({"drivers": [False]}, "field_not_object"),
    ({"drivers": {}}, "field_not_list"),
    ({"drivers": [{"role": "woofer", "model": "W", "hard_excitation_band_hz": [True, 20000]}]}, "field_not_numeric"),
    ({"crossover_candidates": [False]}, "field_not_object"),
    ({"crossover_candidates": {}}, "field_not_list"),
    ({"crossover_candidates": [{"between_roles": ["woofer", "tweeter"]}] * 9}, "field_too_many_items"),
    ({"crossover_candidates": [{"between_roles": ["woofer", "tweeter"], "source": {"value": True}}]}, "field_boolean_forbidden"),
    ({"typo": True}, "unknown_driver_fields"),
])
def test_v2_result_rejects_invalid_shapes(patch, code):
    request = build_driver_research_context(mono_output_topology(card_id=None), _operator_inputs())
    with pytest.raises(CodedFieldError) as caught:
        normalise_driver_research(dict(_research_result(request), **patch))
    assert caught.value.code == code


def _de250_manual() -> dict:
    """``_manual_settings`` with the tweeter declaring B&C's real DE250 pair."""

    manual = deepcopy(_manual_settings())
    tweeter = manual["drivers"][1]
    tweeter["recommended_highpass_hz"] = 1600.0
    tweeter["recommended_highpass_slope_db_per_octave"] = 12.0
    tweeter["hard_excitation_band_hz"] = [1600.0, 22000.0]
    tweeter["measurement_band_hz"] = [1600.0, 20000.0]
    tweeter["required_protection_filters"] = [
        {"kind": "highpass", "cutoff_hz": 1600.0,
         "minimum_slope_db_per_octave": 24.0},
    ]
    return manual


def test_a_computed_target_carries_the_declared_pair_beside_its_projections(
) -> None:
    """The un-fusing (#2897). Two slopes, both on the record, distinguishable."""

    topology = mono_output_topology(card_id=None)
    profile = compute_driver_safety_profile(
        topology,
        manual_settings=_de250_manual(),
        driver_research=None,
    )
    assert not any(i["severity"] == "blocker" for i in profile["issues"])
    tweeter = profile["targets"][1]
    assert tweeter["recommended_highpass_hz"] == 1600.0
    assert tweeter["recommended_highpass_slope_db_per_octave"] == 12.0
    highpass = next(
        item
        for item in tweeter["required_protection_filters"]
        if item["kind"] == "highpass"
    )
    # The derived figure is UNCHANGED: it is still what this build emits and
    # later proves it emitted, so every already-legal graph stays legal.
    assert highpass["cutoff_hz"] == 1600.0
    assert highpass["minimum_slope_db_per_octave"] == 24.0


def test_a_style_default_low_limit_stores_no_declared_pair() -> None:
    """Only a declared limit is stored as the owner pair; the style default is a code figure."""
    manual = _manual_settings()
    for key in ("recommended_highpass_hz", "recommended_highpass_slope_db_per_octave"):
        manual["drivers"][1].pop(key)
    profile = compute_driver_safety_profile(mono_output_topology(card_id=None), manual_settings=manual, driver_research=None)
    tweeter = profile["targets"][1]
    assert "recommended_highpass_hz" not in tweeter
    assert "recommended_highpass_slope_db_per_octave" not in tweeter


def test_stereo_targets_preserve_their_asymmetry() -> None:
    topology = _stereo_topology()
    manual = _stereo_manual_settings()
    explicit = compute_driver_safety_profile(
        topology,
        manual_settings=manual,
        driver_research=None,
    )
    assert not any(i["severity"] == "blocker" for i in explicit["issues"])
    assert {target["target_id"]: target["model"] for target in explicit["targets"]} == {
        "left:woofer": "Left Example W6",
        "left:tweeter": "Left Example T1",
        "right:woofer": "Right Example W6",
        "right:tweeter": "Right Example T1",
    }

    manual["drivers"] = [driver for driver in manual["drivers"] if driver["target_id"].startswith("left:")]
    left_only = compute_driver_safety_profile(topology, manual_settings=manual, driver_research=None)
    assert {target["target_id"]: target["target_values_binding"] for target in left_only["targets"]} == {
        "left:woofer": "explicit_target", "left:tweeter": "explicit_target",
        "right:woofer": "missing", "right:tweeter": "missing",
    }
    assert {"right:woofer:target_specific_values_missing", "right:tweeter:target_specific_values_missing"} <= {
        issue["code"] for issue in left_only["issues"] if issue["severity"] == "blocker"}


def test_stereo_research_request_uses_exact_target_models() -> None:
    request = build_driver_research_context(
        _stereo_topology(),
        _stereo_operator_inputs(),
    )

    assert {
        target["target_id"]: target["manufacturer_and_model"]
        for target in request["targets"]
    } == _stereo_operator_inputs()["target_models"]


@pytest.mark.parametrize(
    ("field", "value", "code"),
    (("target_id", "unknown:tweeter", "research_target_unknown"), ("model", "Wrong T1", "research_model_mismatch")),
)
def test_v2_research_refuses_unknown_target_or_model_mismatch(field: str, value: str, code: str) -> None:
    topology = mono_output_topology(card_id=None)
    inputs = {**_operator_inputs(), "tweeter": "  EXAMPLE   T1  "}
    research = _research_result(build_driver_research_context(topology, inputs))
    research["drivers"][1][field] = value
    with pytest.raises(DriverSafetyProfileError) as caught:
        build_design_draft(
            topology, driver_research=research, manual_settings=_manual_settings(),
            operator_inputs=inputs,
        )
    assert caught.value.code == code


def test_v2_research_accepts_model_case_and_spacing() -> None:
    topology = mono_output_topology(card_id=None)
    inputs = {**_operator_inputs(), "tweeter": "  EXAMPLE   T1  "}
    research = _research_result(build_driver_research_context(topology, inputs))
    research["drivers"][1]["model"] = "example\t t1"
    draft = build_design_draft(
        topology, driver_research=research, manual_settings=_manual_settings(),
        operator_inputs=inputs,
    )
    assert draft["driver_research"]["drivers"][1]["model"] == "example t1"


def test_v2_research_refuses_a_missing_target() -> None:
    topology = mono_output_topology(mode="active_3_way", card_id=None)
    inputs = {**_operator_inputs(), "mid": "Example M3"}
    research = _research_result(build_driver_research_context(topology, inputs))
    research["drivers"] = [driver for driver in research["drivers"] if driver["role"] != "mid"]
    with pytest.raises(DriverSafetyProfileError) as caught:
        build_design_draft(topology, driver_research=research, operator_inputs=inputs)
    assert caught.value.code == "research_targets_missing"


def test_code_policy_refuses_unsafe_peak_and_highpass() -> None:
    # The 2026-08-23 ruling REVERSED the first half of this test, for the same
    # reason #2603 and #2874 reversed the rest of it one layer down: a class
    # figure may not refuse a declaration. A declared peak LOUDER than the
    # tweeter class default used to land `max_effective_peak_above_code_policy`
    # and hold the profile `incomplete`; it now has no blocker, and
    # `resolve_driver_excitation_ceilings` honours -64.0 verbatim rather than
    # clamping it back to -65.
    topology = mono_output_topology(card_id=None)
    louder_than_class_default = _manual_settings()
    louder_than_class_default["drivers"][1]["level_duration_limits"][
        "max_effective_peak_dbfs"
    ] = -64.0
    saved = compute_driver_safety_profile(
        topology,
        manual_settings=louder_than_class_default,
        driver_research=None,
    )
    assert not any(i["severity"] == "blocker" for i in saved["issues"])
    assert _issue_codes(saved) == set()

    # And a target that declares NO level limit at all is confirmable too --
    # the ordinary shape now that the ask requests one only where a maker
    # publishes it.
    undeclared = _manual_settings()
    undeclared["drivers"][1]["level_duration_limits"].pop("max_effective_peak_dbfs")
    no_level = compute_driver_safety_profile(
        topology,
        manual_settings=undeclared,
        driver_research=None,
    )
    assert not any(i["severity"] == "blocker" for i in no_level["issues"])
    assert _issue_codes(no_level) == set()

    # #2603 REVERSED the second half of this test. A declared low limit below
    # the class default used to be refused (`highpass_below_code_policy`);
    # since the 2026-08-17 ruling a sourced manufacturer figure WINS, because
    # the 2 kHz compression-driver default was rejecting B&C's own published
    # 1.6 kHz for the DE250. 1800 Hz is now accepted...
    compression = _topology_with_tweeter_style("compression_driver")
    below_default = _manual_settings()
    tweeter = below_default["drivers"][1]
    tweeter["recommended_highpass_hz"] = 1800.0
    tweeter["hard_excitation_band_hz"] = [1800.0, 22000.0]
    tweeter["measurement_band_hz"] = [1800.0, 20000.0]
    accepted = compute_driver_safety_profile(
        compression,
        manual_settings=below_default,
        driver_research=None,
    )
    assert not any(i["severity"] == "blocker" for i in accepted["issues"])
    assert _issue_codes(accepted) == set()

    # ...and #2874 reversed what stood in its place. A plausibility BLOCKER
    # over a saved declaration is the same class-over-declaration inversion one
    # layer down, so 200 Hz on a compression driver now SAVES with a loud
    # warning naming the number, the band it missed and the anchor. The
    # refusing arm moved to the research-reply intake.
    unsafe_highpass = _manual_settings()
    tweeter = unsafe_highpass["drivers"][1]
    tweeter["recommended_highpass_hz"] = 200.0
    tweeter["hard_excitation_band_hz"] = [200.0, 22000.0]
    tweeter["measurement_band_hz"] = [200.0, 20000.0]
    warned = compute_driver_safety_profile(
        compression,
        manual_settings=unsafe_highpass,
        driver_research=None,
    )
    assert not any(i["severity"] == "blocker" for i in warned["issues"])
    assert [
        issue["code"] for issue in warned["issues"]
        if issue["severity"] == "blocker"
    ] == []
    warning = next(
        issue for issue in warned["issues"]
        if issue["code"] == "tweeter:low_limit_implausible_for_style"
    )
    assert warning["severity"] == "warning"


@pytest.mark.parametrize("style", [None, "dome_tweeter"])
def test_an_implausible_low_limit_refuses_the_research_reply_and_warns_the_typist(style) -> None:
    """#2874's author split, both arms, on the same number."""

    topology = _topology_with_tweeter_style(style) if style else mono_output_topology(card_id=None)
    request = build_driver_research_context(topology, _operator_inputs())

    implausible_reply = _research_result(request)
    tweeter_reply = next(
        driver for driver in implausible_reply["drivers"]
        if driver["role"] == "tweeter"
    )
    tweeter_reply["recommended_highpass_hz"] = 700
    with pytest.raises(DriverSafetyProfileError) as refused:
        build_design_draft(
            topology,
            driver_research=implausible_reply,
            operator_inputs=_operator_inputs(),
        )
    assert refused.value.code == "research_low_limit_implausible"

    # A published figure INSIDE the band passes the intake screen untouched,
    # including one below the class default -- that is the #2603 ruling and it
    # is not reopened here.
    from jasper.active_speaker.driver_safety import (
        validate_research_low_limit_plausibility,
    )

    plausible_reply = _research_result(request)
    next(
        driver for driver in plausible_reply["drivers"]
        if driver["role"] == "tweeter"
    )["recommended_highpass_hz"] = 1600
    validate_research_low_limit_plausibility(plausible_reply, request)
    # ...and a reply that declares nothing is not judged at all.
    validate_research_low_limit_plausibility(_research_result(request), request)

    # The other arm: the same 700 Hz, typed.
    typed = _manual_settings()
    tweeter = typed["drivers"][1]
    tweeter["recommended_highpass_hz"] = 700.0
    tweeter["hard_excitation_band_hz"] = [700.0, 22000.0]
    tweeter["measurement_band_hz"] = [700.0, 20000.0]
    profile = compute_driver_safety_profile(
        topology,
        manual_settings=typed,
        driver_research=None,
    )
    assert not any(i["severity"] == "blocker" for i in profile["issues"])
    warning = next(
        issue for issue in profile["issues"]
        if issue["code"] == "tweeter:low_limit_implausible_for_style"
    )
    assert warning["severity"] == "warning"

def test_an_unknown_driver_type_is_disclosed_on_the_computed_profile() -> None:
    topology = mono_output_topology(card_id=None)
    assert topology.speaker_groups[0].channels[1].driver_style is None, (
        "this test is about a box whose driver type nobody set"
    )

    manual = _manual_settings()
    tweeter = manual["drivers"][1]
    tweeter["recommended_highpass_hz"] = 200.0
    tweeter["hard_excitation_band_hz"] = [200.0, 22000.0]
    tweeter["measurement_band_hz"] = [200.0, 20000.0]

    profile = compute_driver_safety_profile(
        topology,
        manual_settings=manual,
        driver_research=None,
    )
    stored = next(t for t in profile["targets"] if t["role"] == "tweeter")
    assert stored["driver_style"] == "unspecified", (
        "the seam this pins: an unset type is STAMPED, never stored empty"
    )

    warning = next(
        issue for issue in profile["issues"]
        if issue["code"] == "tweeter:low_limit_implausible_for_style"
    )
    assert warning["severity"] == "warning"
    assert warning["target_id"] == stored["target_id"]


def test_declared_compression_driver_style_clears_jts3_shaped_plan() -> None:
    """JTS3 hardware punch #14: a B&C DE250-8 compression tweeter with a real
    ~1.8-2.5 kHz crossover plan.
    """
    jts3_manual = _manual_settings()
    tweeter = jts3_manual["drivers"][1]
    tweeter["recommended_highpass_hz"] = 1600.0
    tweeter["hard_excitation_band_hz"] = [1500.0, 22000.0]
    tweeter["measurement_band_hz"] = [1700.0, 20000.0]
    tweeter["required_protection_filters"] = [
        {"kind": "highpass", "cutoff_hz": 2000.0, "minimum_slope_db_per_octave": 24.0},
    ]

    # Undeclared style is no longer a deadlock: the plausibility band for an
    # unknown-style tweeter is [1250, 20000], and a published 1600 sits inside
    # it, so the plan is believed rather than vetoed.
    undeclared = mono_output_topology(card_id=None)
    undeclared_profile = compute_driver_safety_profile(
        undeclared,
        manual_settings=jts3_manual,
        driver_research=None,
    )
    assert not any(i["severity"] == "blocker" for i in undeclared_profile["issues"])
    undeclared_tweeter = next(
        t for t in undeclared_profile["targets"] if t["role"] == "tweeter"
    )
    # The stale second declaration (2000) lost; the owner (1600) won, and every
    # derived field followed it.
    assert undeclared_tweeter["hard_excitation_band_hz"] == [1600.0, 22000.0]
    assert (
        undeclared_tweeter["required_protection_filters"][0]["cutoff_hz"] == 1600.0
    )

    declared = _topology_with_tweeter_style("compression_driver")
    profile = compute_driver_safety_profile(
        declared,
        manual_settings=jts3_manual,
        driver_research=None,
    )
    assert not any(i["severity"] == "blocker" for i in profile["issues"])
    tweeter_target = next(t for t in profile["targets"] if t["role"] == "tweeter")
    assert tweeter_target["driver_style"] == "compression_driver"


def _issue_codes(profile: dict) -> set[str]:
    return {issue["code"] for issue in profile["issues"]}


def test_driver_style_changes_computed_policy_not_measurement_identity() -> None:
    compression = _topology_with_tweeter_style("compression_driver")
    ribbon = _topology_with_tweeter_style("ribbon_tweeter")
    compression_targets = active_driver_targets(compression)
    ribbon_targets = active_driver_targets(ribbon)
    assert [target["target_fingerprint"] for target in compression_targets] == [
        target["target_fingerprint"] for target in ribbon_targets
    ]

    profile = compute_driver_safety_profile(
        compression,
        manual_settings=_manual_settings(),
        driver_research=None,
    )
    assert profile["targets"][1]["driver_style"] == "compression_driver"
    recomputed = compute_driver_safety_profile(ribbon, manual_settings=_manual_settings(), driver_research=None)
    assert recomputed["targets"][1]["driver_style"] == "ribbon_tweeter"


def _role_only_rows(manual: dict) -> None:
    for driver in manual["drivers"]:
        driver.pop("target_id", None)


_mono_topology = partial(mono_output_topology, card_id=None)


@pytest.mark.parametrize(
    ("mutate", "topology", "code"),
    [
        pytest.param(
            lambda manual: manual["drivers"][1].update({"role": "woofer"}),
            _mono_topology,
            "manual_target_role_mismatch",
            id="role_contradicts_target_id",
        ),
        pytest.param(
            lambda manual: manual["drivers"][1].update(
                {"target_id": "missing:tweeter"}
            ),
            _mono_topology,
            "manual_target_unknown",
            id="target_id_not_in_topology",
        ),
        pytest.param(
            lambda manual: manual["drivers"].append(dict(manual["drivers"][0])),
            _mono_topology,
            "manual_target_bound_twice",
            id="two_rows_name_one_output",
        ),
        pytest.param(
            _role_only_rows,
            _mono_topology,
            "manual_target_missing",
            id="role_only_row_on_a_one_output_role",
        ),
        pytest.param(
            _role_only_rows,
            _stereo_topology,
            "manual_target_missing",
            id="role_only_row_fits_several_outputs",
        ),
    ],
)
def test_manual_target_binding_refuses_contradictions(mutate, topology, code: str) -> None:
    manual = _manual_settings()
    mutate(manual)

    with pytest.raises(DriverSafetyProfileError) as caught:
        compute_driver_safety_profile(
            topology(), manual_settings=manual, driver_research=None,
        )
    assert caught.value.code == code


def test_direct_builder_canonicalizes_manual_values() -> None:
    manual = _manual_settings()
    woofer = manual["drivers"][0]
    woofer["hard_excitation_band_hz"] = [25, 5000]
    woofer["required_protection_filters"][0].pop("family_or_equivalent")

    topology = mono_output_topology(card_id=None)
    profile = compute_driver_safety_profile(
        topology,
        manual_settings=manual,
        driver_research=None,
    )

    assert profile["targets"][0]["hard_excitation_band_hz"] == [25.0, 5000.0]
    assert profile["targets"][0]["required_protection_filters"][0][
        "family_or_equivalent"
    ] == "equivalent_or_steeper"


def test_direct_builder_rejects_boolean_and_unknown_manual_fields() -> None:
    boolean = _manual_settings()
    boolean["drivers"][1]["hard_excitation_band_hz"][0] = True
    with pytest.raises(DriverSafetyProfileError):
        compute_driver_safety_profile(
            mono_output_topology(card_id=None),
            manual_settings=boolean,
            driver_research=None,
        )

    candidate_unknown = _manual_settings()
    candidate_unknown["crossover_candidates"] = [{"typo": True}]
    with pytest.raises(DriverSafetyProfileError) as caught:
        compute_driver_safety_profile(
            mono_output_topology(card_id=None), manual_settings=candidate_unknown,
            driver_research=None,
        )
    assert caught.value.code == "unknown_driver_fields"


# --- #2186: the estimate-friendly research contract -------------------------
#
# Owner ruling 2026-08-06: "anyone can do this ... give us your best guess and
# start from there. There's some risk, but this is an experimental tinker box,
# not a Bose product."  What moved is where a proposed number may COME FROM;
# what did not move is the bound it must clear.  These tests pin both halves.


def _prompt_json_example(prompt: str) -> dict:
    """Return the RESULT SHAPE template parsed as JSON."""

    return json.loads(_prompt_result_shape(prompt))


def _mono_prompt(tweeter_style: str = "dome_tweeter") -> str:
    topology = _topology_with_tweeter_style(tweeter_style)
    return build_driver_research_prompt(
        build_driver_research_context(topology, _operator_inputs())
    )


# A hand-maintained mirror of driver_protection._STYLE_HIGH_PASS_HZ, plus the
# undeclared-style case that falls back to _UNKNOWN_HF_STYLE. Kept honest by
# test_tweeter_style_floor_mirror_covers_every_registered_style below: a mirror
# that silently omits a registered style would quietly narrow every test
# parametrized over it. Each pair's floor is asserted against the real policy
# by those same parametrized tests.
_TWEETER_STYLE_FLOORS = [
    ("compression_driver", 2000.0),
    ("horn_compression_driver", 2000.0),
    ("dome_tweeter", 3000.0),
    ("amt_tweeter", 3000.0),
    ("planar_tweeter", 3500.0),
    ("ribbon_tweeter", 5000.0),
    ("supertweeter", 8000.0),
    ("unknown_high_frequency", 5000.0),
    ("unspecified", 5000.0),
]


def test_tweeter_style_floor_mirror_covers_every_registered_style() -> None:
    """The mirror above must not silently omit a style the policy registers."""

    from jasper.active_speaker.driver_protection import _STYLE_HIGH_PASS_HZ

    missing = sorted(set(_STYLE_HIGH_PASS_HZ) - {style for style, _ in _TWEETER_STYLE_FLOORS})
    assert not missing, (
        "driver_protection._STYLE_HIGH_PASS_HZ registers tweeter styles this "
        f"test file's mirror does not cover: {missing}. Add them to "
        "_TWEETER_STYLE_FLOORS so the parametrized tests actually exercise them."
    )


@pytest.mark.parametrize("style,expected_floor", _TWEETER_STYLE_FLOORS)
def test_prompt_result_shape_template_is_storable_not_gate_refused(
    style: str,
    expected_floor: float,
) -> None:
    """The template taught shapes the gate then refused (#2186 leg 1)."""

    prompt = _mono_prompt(style)
    driver = _prompt_json_example(prompt)["drivers"][0]

    # Feed the template's own values through the real normalise + gate path,
    # standing in as the tweeter of a live two-way.
    topology = _topology_with_tweeter_style(style)
    raw_drivers = [
        {
            "target_id": "mono:woofer",
            "role": "woofer",
            "model": "Example W6",
            **{
                key: deepcopy(_cx120_safety("woofer")[key])
                for key in _cx120_safety("woofer")
            },
        },
        {
            "target_id": "mono:tweeter",
            "role": "tweeter",
            "model": "Example T1",
            "hard_excitation_band_hz": driver["hard_excitation_band_hz"],
            # #2603: the template no longer STATES a protective high-pass for a
            # tweeter -- it declares the driver's minimum recommended crossover
            # and the requirement derives from it. Copying the owner is what
            # makes this test prove the template is storable.
            "recommended_highpass_hz": driver["recommended_highpass_hz"],
            "recommended_highpass_slope_db_per_octave": driver[
                "recommended_highpass_slope_db_per_octave"
            ],
            "measurement_band_hz": driver["measurement_band_hz"],
            "level_duration_limits": driver["level_duration_limits"],
        },
    ]
    manual = normalise_manual_settings(
        {"drivers": raw_drivers, "crossover_candidates": []}
    )
    assert manual is not None
    profile = compute_driver_safety_profile(
        topology, manual_settings=manual, driver_research=None,
    )
    assert profile["issues"] == [], (
        f"the worked example is refused for driver_style={style}: "
        f"{[issue['code'] for issue in profile['issues']]}"
    )
    # The example's low limit tracks this style's figure rather than a
    # constant, and the protective high-pass it DERIVES lands on the same
    # number -- the template teaches one declaration, not two (#2603).
    assert float(driver["recommended_highpass_hz"]) >= expected_floor
    tweeter_target = next(
        t for t in profile["targets"] if t["role"] == "tweeter"
    )
    highpass = next(
        item
        for item in tweeter_target["required_protection_filters"]
        if item["kind"] == "highpass"
    )
    assert highpass["cutoff_hz"] == float(driver["recommended_highpass_hz"])
    # The protocol limit field survives normalisation (the original null
    # defect). Its sibling `max_effective_peak_dbfs` is absent by design since
    # the 2026-08-23 ruling -- and the computed profile has no blocker, which is
    # the half of that ruling this test is the guard for.
    assert driver["level_duration_limits"].get("max_sweep_duration_s") is not None
    assert "max_effective_peak_dbfs" not in driver["level_duration_limits"]


def test_prompt_asks_for_a_best_estimate_declared_as_one() -> None:
    """The ask ranks its own answers instead of stonewalling on null."""

    prompt = _mono_prompt()

    # The retired absolute. Its removal is the whole ruling; a re-added ban
    # would deadlock every driver whose protection numbers are unpublished.
    assert "Never estimate from a similar model" not in prompt
    assert "null is a correct answer, not a failure" not in prompt

    # The retired #2186 posture. Both sentences are gone, not reworded:
    # "conservative" must not survive anywhere in the ask.
    assert "conservative" not in prompt.lower()

    assert "best reality-grounded engineering estimate" in prompt
    assert "from the driver's published facts and physics" in prompt
    assert "an estimate should look like one" in prompt
    assert "Declare every estimate as an estimate" in prompt
    assert "Use null only for a field with no engineering basis at all" in prompt

    # Operator authority over installation choices is NOT part of the ruling
    # and must survive it intact.
    assert "Never infer physical installation choices" in prompt

    # A constraint the researcher was never told about cannot be satisfied.
    assert "Nest the bands" in prompt


@pytest.mark.parametrize("style,expected_floor", _TWEETER_STYLE_FLOORS)
def test_prompt_limits_are_read_from_code_policy_not_restated(
    style: str,
    expected_floor: float,
) -> None:
    """The bounds in the ask come from the one owner of that policy."""

    from jasper.active_speaker.driver_protection import driver_protection_profile

    policy = driver_protection_profile("tweeter", driver_style=style)
    assert policy.min_highpass_hz == expected_floor

    prompt = _mono_prompt(style)
    limits_block, _, _ = prompt.partition("\nRESULT SHAPE\n")
    _, _, limits_block = limits_block.partition("\nLIMITS\n")
    assert limits_block, "prompt has no LIMITS section"

    # #2603: the style figure is no longer stated as a required MINIMUM -- a
    # published manufacturer number below it now wins. What the ask states is
    # the PLAUSIBILITY band derived from that same figure, so the bound still
    # cannot drift from the policy it is read out of.
    band = driver_low_limit_plausibility_band_hz("tweeter", driver_style=style)
    assert band == (
        expected_floor / LOW_LIMIT_PLAUSIBILITY_FACTOR,
        expected_floor * LOW_LIMIT_PLAUSIBILITY_FACTOR,
    )
    assert (
        f"mono:tweeter: recommended_highpass_hz between {band[0]:g} and "
        f"{band[1]:g} if published, else null"
        in limits_block
    )
    # A floor read as a target would talk a researcher DOWN from a stricter
    # published requirement.
    assert "not recommended values" in limits_block
    assert "the published one wins" in limits_block

    # No level bound is stated, for either driver. The section carried
    # `max_effective_peak_dbfs at or below <class default>` until 2026-08-23 --
    # a code figure a researcher had to clear, whose reply this build then read
    # as a declaration. The owner struck it.
    assert "max_effective_peak_dbfs" not in limits_block
    assert f"at or below {policy.max_auto_level_dbfs:g}" not in limits_block
    # The woofer has no high-pass floor and no level bound, so it contributes
    # no LIMITS line at all rather than an invented one.
    assert "mono:woofer:" not in limits_block


@pytest.mark.parametrize("declared", [
    # "Required, numbers unpublished" is unstorable (#2186 leg 2): under the
    # best-estimate contract (#2195) the honest answer to an unpublished
    # protective cutoff is the researcher's best estimate, never null.
    [{
        "kind": "highpass",
        "cutoff_hz": None,
        "minimum_slope_db_per_octave": None,
        "family_or_equivalent": "equivalent_or_steeper",
    }],
    # Half a filter is refused for the same reason, not quietly half-stored.
    [{"kind": "highpass", "cutoff_hz": 3000}],
])
def test_protection_filter_without_numbers_is_refused(declared) -> None:
    from jasper.active_speaker.driver_safety import _normalise_protection_filters

    with pytest.raises(DriverSafetyProfileError) as excinfo:
        _normalise_protection_filters(declared, "driver.required_protection_filters")
    assert excinfo.value.code == "protection_filter_numbers_missing"


# --- The field case: Dayton CX120-8 on jts5, 2026-08-06 ---------------------
#
# A real coax whose datasheet publishes usable ranges (90-8500 / 4500-20000)
# and sensitivities (88.5 / 89.2) and nothing else the safety profile needs.
# Under the old ask this driver could not be commissioned without nine
# hand-typed numbers; under the estimate contract it commissions from the
# published facts plus conservative estimates the operator reviews.


def _cx120_safety(role: str, *, tweeter_peak_dbfs: float = -65) -> dict:
    """The safety block an estimating researcher returns for one CX120 section."""

    if role == "woofer":
        return {
            # Published usable range.
            "hard_excitation_band_hz": [90, 8500],
            # Estimated: no published protective low-pass for the woofer section.
            "required_protection_filters": [{
                "kind": "lowpass",
                "cutoff_hz": 3000,
                "minimum_slope_db_per_octave": 24,
            }],
            "measurement_band_hz": [100, 8000],
            # Protocol discipline, not a datasheet fact.
            "level_duration_limits": {
                "max_effective_peak_dbfs": -20,
                "max_sweep_duration_s": 4,
            },
            "cabinet": {"enclosure_kind": "sealed"},
        }
    return {
        "hard_excitation_band_hz": [4500, 20000],
        # Estimated from a 25 mm dome with no published Fs. Clears the
        # dome_tweeter code-policy floor of 3000 Hz with room to spare.
        "recommended_highpass_hz": 4500,
        "recommended_highpass_slope_db_per_octave": 24,
        "measurement_band_hz": [4500, 18000],
        "level_duration_limits": {
            # ``None`` omits the key entirely -- the ordinary reply since the
            # 2026-08-23 ruling, since Dayton publish no level limit.
            **(
                {}
                if tweeter_peak_dbfs is None
                else {"max_effective_peak_dbfs": tweeter_peak_dbfs}
            ),
            "max_sweep_duration_s": 4,
        },
        "cabinet": {"enclosure_kind": "sealed"},
    }


_CX120_MODELS = {
    "woofer": "Dayton Audio CX120-8 (woofer section)",
    "tweeter": "Dayton Audio CX120-8 (tweeter section)",
}


def _cx120_operator_inputs() -> dict[str, str]:
    return {
        "woofer": _CX120_MODELS["woofer"],
        "tweeter": _CX120_MODELS["tweeter"],
        "notes": "Sealed coax bench cabinet",
    }


_CX120_SENSITIVITY = {"woofer": 88.5, "tweeter": 89.2}


def _cx120_manual_settings(*, tweeter_peak_dbfs: float = -65) -> dict:
    normalised = normalise_manual_settings({
        "drivers": [
            {
                "target_id": f"mono:{role}",
                "role": role,
                "model": _CX120_MODELS[role],
                "sensitivity_db_2v83_1m": _CX120_SENSITIVITY[role],
                **_cx120_safety(role, tweeter_peak_dbfs=tweeter_peak_dbfs),
            }
            for role in ("woofer", "tweeter")
        ],
        "crossover_candidates": [],
    })
    assert normalised is not None
    return normalised


def _cx120_research(request: dict, *, estimating: bool) -> dict:
    """The reply, either estimating (new contract) or honest-null (old one)."""

    drivers = []
    for target in request["targets"]:
        role = target["role"]
        safety = deepcopy(_cx120_safety(role))
        if not estimating:
            # Exactly what the retired "null is a correct answer" rule produced:
            # the requirement is asserted, its numbers are not.
            safety["required_protection_filters"] = [{
                "kind": "lowpass" if role == "woofer" else "highpass",
                "cutoff_hz": None,
                "minimum_slope_db_per_octave": None,
                "family_or_equivalent": "equivalent_or_steeper",
            }]
            safety["level_duration_limits"] = {
                "max_effective_peak_dbfs": None,
                "max_sweep_duration_s": None,
            }
        drivers.append({
            "target_id": target["target_id"],
            "role": role,
            "model": target["manufacturer_and_model"],
            "sensitivity_db_2v83_1m": _CX120_SENSITIVITY[role],
            **safety,
            "sources": ["https://example.test/cx120"],
        })
    return {
        "artifact_schema_version": 2,
        "kind": DRIVER_RESEARCH_KIND,
        "drivers": drivers,
        "crossover_candidates": [],
    }


def _cx120_setup() -> tuple[OutputTopology, dict, dict]:
    topology = _topology_with_tweeter_style("dome_tweeter")
    manual = _cx120_manual_settings()
    request = build_driver_research_context(
        topology, _cx120_operator_inputs()
    )
    return topology, manual, request


def test_cx120_honest_null_reply_is_refused_loudly_never_dropped() -> None:
    """Direction 1: the artifact that deadlocked jts5 fails LOUDLY."""

    topology, manual, request = _cx120_setup()

    with pytest.raises(DriverSafetyProfileError) as excinfo:
        build_design_draft(
            topology,
            driver_research=_cx120_research(request, estimating=False),
            manual_settings=manual,
            operator_inputs=_cx120_operator_inputs(),
        )

    assert excinfo.value.code == "protection_filter_numbers_missing"


def test_cx120_estimating_reply_prefills_and_confirms_with_no_issues() -> None:
    topology, manual, request = _cx120_setup()
    research = _cx120_research(request, estimating=True)

    draft = build_design_draft(
        topology,
        driver_research=research,
        manual_settings=manual,
        operator_inputs=_cx120_operator_inputs(),
        created_at="2026-08-06T12:00:00Z",
    )

    profile = design_draft_view(draft)["driver_safety_profile"]
    assert profile["issues"] == []
    assert not any(i["severity"] == "blocker" for i in profile["issues"])
    assert profile["authority"] == "operator_visible_values"


def _cx120_profile(*, tweeter_peak_dbfs: float | None) -> dict:
    topology = _topology_with_tweeter_style("dome_tweeter")
    manual = _cx120_manual_settings(tweeter_peak_dbfs=tweeter_peak_dbfs)
    draft = build_design_draft(
        topology,
        driver_research=None,
        manual_settings=manual,
        operator_inputs=_cx120_operator_inputs(),
        created_at="2026-08-06T12:00:00Z",
    )
    profile = design_draft_view(draft)["driver_safety_profile"]
    assert profile["issues"] == []
    return profile


def test_the_ask_no_longer_writes_a_level_ceiling_it_will_read_back() -> None:
    """The retired round trip, pinned as its own absence."""

    from jasper.active_speaker.driver_protection import driver_protection_profile

    policy = driver_protection_profile("tweeter", driver_style="dome_tweeter")
    prompt = _mono_prompt()

    # No injected number, in the template or in the prose.
    assert (
        "max_effective_peak_dbfs"
        not in _prompt_json_example(prompt)["drivers"][0]["level_duration_limits"]
    )
    assert f"at or below {policy.max_auto_level_dbfs:g}" not in prompt
    assert "send exactly the ceiling" not in prompt

    # Absence delegates, through the real resolver.
    undeclared = _cx120_profile(tweeter_peak_dbfs=None)
    tweeter_fp = next(
        t["target_fingerprint"] for t in undeclared["targets"] if t["role"] == "tweeter"
    )
    _band, derived = resolve_driver_excitation_ceilings(
        undeclared,
        tweeter_fp,
    )
    assert derived == pytest.approx(-20.7)
    assert derived != policy.max_auto_level_dbfs

    # A declared value is honoured literally, in BOTH directions from the class
    # figure. Louder used to be clamped back to it (and refused at save); that
    # was a code figure overruling a declaration, and it is gone.
    for declared in (policy.max_auto_level_dbfs - 1, policy.max_auto_level_dbfs + 1):
        profile = _cx120_profile(tweeter_peak_dbfs=declared)
        _band, literal = resolve_driver_excitation_ceilings(
            profile,
            next(
                t["target_fingerprint"]
                for t in profile["targets"]
                if t["role"] == "tweeter"
            ),
        )
        assert literal == pytest.approx(declared)


def test_prompt_asks_for_a_published_level_limit_or_none_at_all() -> None:
    """The guidance has to survive being read literally."""

    prompt = _mono_prompt()
    assert "a ceiling is not a recommendation" not in prompt
    assert "send exactly the ceiling" not in prompt
    assert "use -20 for a woofer" not in prompt
    # One rule: publish it or omit it.
    assert "ONLY when the manufacturer publishes a level limit" in prompt
    assert "Omit the key entirely when they publish none" in prompt
    # Omission is not a gap to be filled with an estimate, which is exactly
    # what the general estimate contract would otherwise tell it to do.
    assert "Never estimate it, and never send a protocol default" in prompt
    # And what fills the silence is named, so the omission does not read as a
    # missing safety bound.
    assert (
        "declared sensitivity against its low-frequency sibling's own limit"
        in prompt
    )


@pytest.mark.parametrize(
    "field,mutation,expected_code",
    [
        # An implausible low limit used to be a case here. It moved out with
        # #2874: a SAVED declaration is operator-authored, and refusing one on
        # a class anchor is the class-over-declaration inversion that ruling
        # ends. It is now a warning that saves, and the refusing arm sits at
        # the research-reply intake -- both pinned in
        # ``test_an_implausible_low_limit_refuses_the_research_reply_and_warns_the_typist``.
        # An estimate louder than the high-frequency class default used to be
        # the level case here. It left with the 2026-08-23 ruling for the same
        # reason the low limit left with #2874: a class figure is not entitled
        # to refuse a declaration. A declared peak is now honoured verbatim,
        # and the only bound left on it is digital full scale -- a real
        # no-headroom bound, refused at the parse
        # (``_normalise_level_duration_limits``: "must be <= 0"), which is why
        # it cannot be expressed as an issue code here. What remains in this
        # object is the one protocol number, and a reply that omits it is still
        # incomplete however well sourced it is.
        (
            "level_duration_limits",
            {"max_effective_peak_dbfs": -20},
            "tweeter:max_sweep_duration_s_missing",
        ),
        # Nesting: a measurement band reaching outside the hard excitation
        # band. Since #2870 deleted the crossover search band this is the ONLY
        # nesting relationship left, so it carries the whole clamp on its own.
        #
        # The UPPER edge, since #2603: the analysis window's LOWER edge is now
        # DERIVED (clamped up into the allowed band by
        # ``apply_driver_low_limit``), so a below-the-floor analysis window is
        # structurally impossible rather than merely refused. The upper edge is
        # still declared, still unnested-able, and still refused by name.
        # Deleting this clamp left every test in the suite green before #2186,
        # so it is pinned here rather than assumed.
        (
            "measurement_band_hz",
            [4500, 25000],
            "tweeter:measurement_band_outside_hard_band",
        ),
    ],
)
def test_estimate_provenance_never_buys_past_a_code_policy_clamp(
    field: str,
    mutation: object,
    expected_code: str,
) -> None:
    """The non-negotiable half of the ruling."""

    topology = _topology_with_tweeter_style("dome_tweeter")
    raw_drivers = [
        {
            "target_id": f"mono:{role}",
            "role": role,
            "model": _CX120_MODELS[role],
            **_cx120_safety(role),
        }
        for role in ("woofer", "tweeter")
    ]
    tweeter_raw = next(d for d in raw_drivers if d["role"] == "tweeter")
    tweeter_raw[field] = mutation
    manual = normalise_manual_settings(
        {"drivers": raw_drivers, "crossover_candidates": []}
    )
    assert manual is not None

    profile = compute_driver_safety_profile(
        topology,
        manual_settings=manual,
        driver_research=None,
    )
    codes = [issue["code"] for issue in profile["issues"]]
    assert expected_code in codes, codes
    assert any(i["severity"] == "blocker" for i in profile["issues"])

    # Nothing was rewritten behind the operator's back: the refused value is
    # still exactly what was entered.
    assert next(t for t in profile["targets"] if t["role"] == "tweeter")[field] == mutation


@pytest.mark.parametrize("budget,accepted", [
    ({}, True), ({"max_filters": 3, "boost_floor_hz": 300, "max_gain_db": 8, "max_giveback_db": 4}, True),
    ({"max_filters": 0}, False), ({"max_filters": 9}, False), ({"max_filters": 1.5}, False),
    ({"max_filters": True}, False), ({"boost_floor_hz": 0}, False), ({"boost_floor_hz": float("nan")}, False),
    ({"max_gain_db": 0}, False), ({"max_giveback_db": 0}, True),
    ({"max_gain_db": -1}, False), ({"max_gain_db": 13}, False), ({"max_gain_db": True}, False),
    ({"max_giveback_db": -1}, False), ({"max_giveback_db": 19}, False),
    ({"max_giveback_db": float("inf")}, False), ({"extra": 1}, False), (None, False),
])
def test_declared_target_fit_budget_round_trip_and_refusal(budget, accepted):
    topology = mono_output_topology(card_id=None)
    manual = _manual_settings()
    manual["drivers"][0]["fit_budget"] = budget
    if not accepted:
        with pytest.raises(DriverSafetyProfileError):
            compute_driver_safety_profile(topology, manual_settings=manual, driver_research=None)
        return
    draft = build_design_draft(topology, manual_settings=manual, created_at="2026-09-12T00:00:00Z")
    profile = design_draft_view(draft)["driver_safety_profile"]
    assert profile["targets"][0].get("fit_budget", {}) == budget


@pytest.mark.parametrize("missing", ["level_duration_limits", "measurement_band_hz", "hard_excitation_band_hz"])
def test_apply_requires_only_the_floor_but_measurement_requires_its_inputs(missing):
    topology = mono_output_topology(card_id=None)
    manual = _manual_settings()
    manual["crossover_candidates"] = [{"between_roles": ["woofer", "tweeter"],
        "frequency_hz": 5500, "filter_type": "Linkwitz-Riley", "slope_db_per_octave": 24}]
    manual["drivers"][1].pop("recommended_highpass_hz")
    manual["drivers"][1].pop("recommended_highpass_slope_db_per_octave")
    manual["drivers"][1].pop(missing)
    draft = build_design_draft(topology, manual_settings=manual)
    with pytest.raises(MeasurementGraphRefused) as refused:
        load_tuning_declaration(topology, design_draft=draft)
    assert refused.value.code == "tweeter:required_highpass_missing"
    assert refused.value.detail["target_id"] == "mono:tweeter"
    assert str(refused.value) == refused.value.detail["message"]
    manual["drivers"][1]["recommended_highpass_hz"] = 5000
    draft = build_design_draft(topology, manual_settings=manual)
    applied = load_tuning_declaration(topology, design_draft=draft)
    assert applied.protection_sections_by_role["tweeter"]
    profile = design_draft_view(draft)["driver_safety_profile"]
    tweeter = next(t for t in profile["targets"] if t["role"] == "tweeter")
    with pytest.raises(ExcitationSafetyPlanError) as refused_measurement:
        driver_excitation_limits(topology, profile, tweeter["target_fingerprint"], target_id="tweeter")
    assert refused_measurement.value.code == ExcitationSafetyPlanRefusal.MEASUREMENT_INPUTS_INVALID.value
    assert refused_measurement.value.detail["target_id"] == "mono:tweeter"
    assert refused_measurement.value.detail["code"] == "tweeter:" + missing.replace("_hz", "") + "_missing"


@pytest.mark.parametrize("missing", ["highpass", "lowpass"])
def test_apply_names_the_mid_target_when_a_required_corner_is_missing(missing):

    topology = mono_output_topology(mode="active_3_way", card_id=None)
    manual = _manual_settings()
    mid = {"target_id": "mono:mid", "role": "mid", "model": "Mid"}
    if missing != "highpass":
        mid["recommended_highpass_hz"] = 300
    if missing != "lowpass":
        mid["required_protection_filters"] = [{"kind": "lowpass", "cutoff_hz": 5000, "minimum_slope_db_per_octave": 24}]
    manual["drivers"].append(mid)
    with pytest.raises(MeasurementGraphRefused) as refused:
        load_tuning_declaration(topology, design_draft=build_design_draft(topology, manual_settings=manual))
    assert refused.value.code == f"mid:required_{missing}_missing"
    assert refused.value.detail["target_id"] == "mono:mid"
