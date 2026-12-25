# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import pytest

import jasper.active_speaker.declaration_vocabulary as vocabulary_mod
from jasper.active_speaker import preset_binding
from jasper.active_speaker.crossover_preview import build_crossover_preview
from jasper.active_speaker.tone_plan import load_active_speaker_preset
from jasper.active_speaker.crossover_preview import (
    DEFAULT_FILTER_TYPE,
    DEFAULT_SLOPE_DB_PER_OCTAVE,
)
from jasper.active_speaker.design_draft import (
    DRIVER_RESEARCH_KIND,
    ActiveSpeakerDesignDraftError,
    normalise_manual_settings,
)
from jasper.active_speaker.profile import (
    SUPPORTED_CROSSOVER_TYPES,
    SUPPORTED_LR_ORDERS,
    ActiveSpeakerConfigError,
)
from jasper.active_speaker.declaration_vocabulary import (
    declared_filter_type_compiles,
    declared_slope_db_per_octave_compiles,
    supported_declaration_filter_types,
    supported_declaration_slopes_db_per_octave,
)
from jasper.output.topology import OutputTopology
from tests.active_speaker_fixtures import mono_output_topology, research_design_draft


def _topology() -> OutputTopology:
    return mono_output_topology()


def _stereo_topology(*, way_count: int) -> OutputTopology:
    """The mono fixture's stereo twin: one group per side, lanes contiguous."""

    roles = ["woofer", "mid", "tweeter"] if way_count == 3 else ["woofer", "tweeter"]
    raw = _topology().to_dict()
    raw["topology_id"] = f"bench_stereo_{way_count}way"
    raw["speaker_groups"] = [
        {
            "id": side,
            "label": f"{side.capitalize()} speaker",
            "kind": side,
            "mode": f"active_{way_count}_way",
            "channels": [
                {
                    "role": role,
                    "physical_output_index": index * way_count + offset,
                    "identity_verified": True,
                }
                | (
                    {
                        "startup_muted": True,
                        "protection_required": True,
                    }
                    if role == "tweeter"
                    else {}
                )
                for offset, role in enumerate(roles)
            ],
        }
        for index, side in enumerate(("left", "right"))
    ]
    raw["routing"] = {
        "main_left_group_id": "left",
        "main_right_group_id": "right",
        "mono_group_id": None,
        "subwoofer_group_ids": [],
    }
    return OutputTopology.from_mapping(raw)


def _driver_research(
    *,
    frequency_hz: float = 2500,
    way_count: int = 2,
) -> dict:
    drivers = [
        {
            "role": "woofer",
            "manufacturer": "Dayton Audio",
            "model": "Epique E150HE-44",
            "usable_frequency_range_hz": [45, 5000],
            "recommended_lowpass_hz": frequency_hz,
            "sources": ["https://example.test/woofer"],
        },
        {
            "role": "tweeter",
            "manufacturer": "Eminence",
            "model": "F110M-8",
            # #2603: one owner. This used to declare the tweeter's minimum
            # recommended crossover AS the crossover frequency, with a separate
            # lower do_not_test_below_hz doing the actual refusing. Those are
            # now the same number, so the fixture states the real shape -- a
            # driver whose minimum is BELOW where the design crosses it -- and
            # do_not_test_below_hz is RETIRED rather than derived
            # (driver_protection.py's ruling block says why deriving it would
            # have made #2491's load gate unreachable).
            "recommended_highpass_hz": 1500,
            "sources": ["https://example.test/tweeter"],
        },
    ]
    candidates = [
        {
            "between_roles": ["woofer", "tweeter"],
            "frequency_hz": frequency_hz,
            "filter_type": "Linkwitz-Riley",
            "slope_db_per_octave": 24,
            "confidence": "medium",
        }
    ]
    if way_count == 3:
        drivers.insert(1, {
            "role": "mid",
            "manufacturer": "Example",
            "model": "Mid driver",
            "usable_frequency_range_hz": [250, 5000],
            "recommended_highpass_hz": 450,
            "recommended_lowpass_hz": frequency_hz,
            "sources": ["https://example.test/mid"],
        })
        candidates = [
            {
                "between_roles": ["woofer", "mid"],
                "frequency_hz": 450,
                "filter_type": "Linkwitz-Riley",
                "slope_db_per_octave": 24,
                "confidence": "medium",
            },
            {
                "between_roles": ["mid", "tweeter"],
                "frequency_hz": frequency_hz,
                "filter_type": "Linkwitz-Riley",
                "slope_db_per_octave": 24,
                "confidence": "medium",
            },
        ]
    return {
        "kind": DRIVER_RESEARCH_KIND,
        "drivers": drivers,
        "crossover_candidates": candidates,
    }


def _crossover_preview(
    topology: OutputTopology,
    *,
    frequency_hz: float = 2500,
    way_count: int = 2,
) -> dict:
    return build_crossover_preview(research_design_draft(
        topology, _driver_research(frequency_hz=frequency_hz, way_count=way_count),
        created_at="2026-06-10T12:00:00Z",
    ))


def test_default_active_speaker_preset_is_epique_f110m_safe_bringup() -> None:
    preset = load_active_speaker_preset()

    assert preset.preset_id == "epique-e150he44-eminence-f110m8-safe-v1"
    assert preset.name == "Dayton Epique E150HE-44 + Eminence F110M-8 safe bring-up"
    assert preset.crossover_regions[0].fc_hz == 2500
    assert preset.safety.max_commissioning_level_db_spl == 85


# --- The vocabulary /sound/ may OFFER ----------------------------------------
#
# The editor used to offer a wider vocabulary than this module builds
# ("Butterworth" in the filter picker, any multiple of 6 dB/octave in a free
# slope field), and the mismatch surfaced only as the
# ``crossover_preview_filter_unsupported`` blocker several screens later. The
# offer is derived now, so these pin the DERIVATION rather than today's
# membership: widening the supported sets must move the offer with them.


def test_offered_filter_types_are_one_per_supported_target_type() -> None:
    offered = supported_declaration_filter_types()

    assert len(offered) == len(SUPPORTED_CROSSOVER_TYPES)
    assert {
        vocabulary_mod._normalise_filter_type(spelling) for spelling in offered
    } == SUPPORTED_CROSSOVER_TYPES


def test_offered_slopes_are_one_per_supported_order_ascending() -> None:
    offered = supported_declaration_slopes_db_per_octave()

    assert list(offered) == sorted(offered)
    assert {
        vocabulary_mod._slope_to_lr_order(slope) for slope in offered
    } == SUPPORTED_LR_ORDERS


def test_a_supported_filter_with_no_declared_spelling_is_loud(monkeypatch) -> None:
    """Silently omitting it would narrow the offer back to what it was."""
    monkeypatch.setattr(
        vocabulary_mod,
        "SUPPORTED_CROSSOVER_TYPES",
        SUPPORTED_CROSSOVER_TYPES | {"Bessel"},
    )

    with pytest.raises(ActiveSpeakerConfigError, match="Bessel"):
        supported_declaration_filter_types()


def test_everything_offered_compiles_and_so_do_household_spellings() -> None:
    for spelling in supported_declaration_filter_types():
        assert declared_filter_type_compiles(spelling)
    # Wider than the offer on purpose: a declaration written by hand or by the
    # research assistant may spell the same filter differently.
    assert declared_filter_type_compiles("LR")
    assert declared_filter_type_compiles("linkwitz riley")
    assert not declared_filter_type_compiles("Butterworth")
    assert not declared_filter_type_compiles("")
    assert not declared_filter_type_compiles(None)

    for slope in supported_declaration_slopes_db_per_octave():
        assert declared_slope_db_per_octave_compiles(slope)
    assert not declared_slope_db_per_octave_compiles(18)
    assert not declared_slope_db_per_octave_compiles(6)
    assert not declared_slope_db_per_octave_compiles(0)
    assert not declared_slope_db_per_octave_compiles("twenty-four")


def test_preview_defaults_are_members_of_the_offer() -> None:
    """The /sound/ editor pre-selects these."""
    assert DEFAULT_FILTER_TYPE in supported_declaration_filter_types()
    assert DEFAULT_SLOPE_DB_PER_OCTAVE in supported_declaration_slopes_db_per_octave()


def test_an_alias_for_an_unsupported_filter_is_not_a_filter(monkeypatch) -> None:
    """``"lr"`` is an alias, not a second owner of what compiles."""
    monkeypatch.setattr(vocabulary_mod, "SUPPORTED_CROSSOVER_TYPES", {"Bessel"})

    assert not declared_filter_type_compiles("LR")
    assert not declared_filter_type_compiles("Linkwitz-Riley")


def _preview_with_filter(
    topology: OutputTopology, *, filter_type: object, slope: object
) -> dict:
    """A preview whose crossovers declare ``filter_type`` / ``slope``."""

    preview = _crossover_preview(topology, frequency_hz=2500, way_count=2)
    for group in preview["groups"]:
        for crossover in group["crossovers"]:
            for entry in crossover["filters"]:
                entry["filter_type"] = filter_type
                entry["slope_db_per_octave"] = slope
    return preview


def test_every_entry_accepted_crossover_vocabulary_compiles() -> None:
    """The entry gate accepts only what this compiler builds."""
    topology = _topology()
    for filter_type in supported_declaration_filter_types():
        for slope in supported_declaration_slopes_db_per_octave():
            preview = _preview_with_filter(
                topology, filter_type=filter_type, slope=slope
            )

            preset, issues, _gates = preset_binding.compile_preset_from_crossover_preview(
                topology, preview
            )

            codes = {issue["code"] for issue in issues}
            assert "crossover_preview_filter_unsupported" not in codes, issues
            assert preset is not None, issues
            assert preset.crossover_regions[0].order == slope / 6


def test_the_late_filter_blocker_is_now_unreachable_from_the_draft() -> None:
    """Same value, two gates — and the entry gate is the one that fires first."""
    topology = _topology()
    for filter_type, slope in (("Butterworth", 24), ("Linkwitz-Riley", 18)):
        preview = _preview_with_filter(topology, filter_type=filter_type, slope=slope)

        _preset, issues, _gates = preset_binding.compile_preset_from_crossover_preview(
            topology, preview
        )

        blocker = next(
            issue
            for issue in issues
            if issue["code"] == "crossover_preview_filter_unsupported"
        )
        # The blocker names the same sets the entry gate offers, read from the
        # accessors rather than spelled in prose that 4.1 would leave stale.
        for offered in (
            *supported_declaration_filter_types(),
            *(f"{s:g}" for s in supported_declaration_slopes_db_per_octave()),
        ):
            assert offered in blocker["message"], (offered, blocker)
        with pytest.raises(ActiveSpeakerDesignDraftError):
            normalise_manual_settings(
                {
                    "crossover_candidates": [
                        {
                            "between_roles": ["woofer", "tweeter"],
                            "frequency_hz": 2500,
                            "filter_type": filter_type,
                            "slope_db_per_octave": slope,
                        }
                    ]
                }
            )


def test_compile_preset_from_crossover_preview_sets_polarity_and_delay() -> None:
    topology = _stereo_topology(way_count=2)
    preview = _crossover_preview(topology, frequency_hz=2500, way_count=2)
    for group in preview["groups"]:
        crossover = group["crossovers"][0]
        crossover["lower_polarity"] = "non-inverted"
        crossover["upper_polarity"] = "inverted"
        crossover["delay_ms"] = 0.3
        crossover["delay_target_role"] = "woofer"

    preset, issues, _gates = preset_binding.compile_preset_from_crossover_preview(
        topology, preview
    )

    assert preset is not None, issues
    region = preset.crossover_regions[0]
    assert region.lower_polarity == "non-inverted"
    assert region.upper_polarity == "inverted"
    assert region.delay_ms == 0.3
    assert region.delay_target_driver == "woofer"


def test_compile_preset_from_crossover_preview_omits_polarity_and_delay_by_default() -> None:
    # Legacy-shaped preview (no persisted working-crossover values): the
    # region stays byte-identical to the pre-Slice-0 schema defaults.
    topology = _topology()
    preview = _crossover_preview(topology, frequency_hz=2500, way_count=2)

    preset, issues, _gates = preset_binding.compile_preset_from_crossover_preview(
        topology, preview
    )

    assert preset is not None, issues
    region = preset.crossover_regions[0]
    assert region.lower_polarity == "non-inverted"
    assert region.upper_polarity == "non-inverted"
    assert region.delay_ms is None
    assert region.delay_target_driver is None


def test_compile_preset_from_crossover_preview_stereo_polarity_mismatch_blocks() -> None:
    topology = _stereo_topology(way_count=2)
    preview = _crossover_preview(topology, frequency_hz=2500, way_count=2)
    left_group = next(g for g in preview["groups"] if g["kind"] == "left")
    left_group["crossovers"][0]["lower_polarity"] = "inverted"

    preset, issues, _gates = preset_binding.compile_preset_from_crossover_preview(
        topology, preview
    )

    assert preset is None
    assert "crossover_preview_stereo_values_differ" in {
        issue["code"] for issue in issues
    }


def test_compile_preset_from_crossover_preview_stereo_delay_mismatch_blocks() -> None:
    topology = _stereo_topology(way_count=2)
    preview = _crossover_preview(topology, frequency_hz=2500, way_count=2)
    right_group = next(g for g in preview["groups"] if g["kind"] == "right")
    right_group["crossovers"][0]["delay_ms"] = 0.5
    right_group["crossovers"][0]["delay_target_role"] = "woofer"

    preset, issues, _gates = preset_binding.compile_preset_from_crossover_preview(
        topology, preview
    )

    assert preset is None
    assert "crossover_preview_stereo_values_differ" in {
        issue["code"] for issue in issues
    }


@pytest.mark.parametrize("sides", [1, 2])
def test_a_three_way_declaration_compiles_every_crossover_and_output(sides) -> None:
    topology = (
        mono_output_topology(mode="active_3_way")
        if sides == 1
        else _stereo_topology(way_count=3)
    )
    preview = _crossover_preview(topology, frequency_hz=2800, way_count=3)

    preset, issues, _gates = preset_binding.compile_preset_from_crossover_preview(
        topology, preview
    )

    assert preset is not None, issues
    assert [
        (region.lower_driver, region.upper_driver, region.fc_hz)
        for region in preset.crossover_regions
    ] == [("woofer", "mid", 450), ("mid", "tweeter", 2800)]
    assert [
        (output.index, output.driver_role) for output in preset.channel_map.outputs
    ] == list(enumerate(["woofer", "mid", "tweeter"] * sides))


@pytest.mark.parametrize(
    ("overrides", "sub_output", "code"),
    [
        ({"status": "blocked"}, 2, "crossover_preview_not_ready"),
        # Mains hold outputs 0 and 1, so a subwoofer is legal on output 2 only.
        ({}, 5, "active_subwoofer_output_not_contiguous"),
    ],
)
def test_a_refused_declaration_compiles_to_no_preset(overrides, sub_output, code) -> None:
    raw = mono_output_topology(with_subwoofer=True).to_dict()
    raw["speaker_groups"][1]["channels"][0]["physical_output_index"] = sub_output
    topology = OutputTopology.from_mapping(raw)
    preview = _crossover_preview(topology) | overrides

    preset, issues, _gates = preset_binding.compile_preset_from_crossover_preview(
        topology, preview
    )

    assert preset is None
    assert [issue["code"] for issue in issues] == [code]


# --- Manual /sound/ form entry path, end to end ------------------------------
#
# The tests above hand-mutate an already-built preview dict, which never
# exercises _normalise_candidate's validation or crossover_preview's
# between_roles realignment. These two start from a manual_settings candidate
# shaped exactly like jasper/active_speaker/design_draft.py's manualSettingsPayload
# (deploy/assets/sound-profile/js/main.js) sends, and follow it through the
# real chain: build_design_draft -> build_crossover_preview ->
# compile_preset_from_crossover_preview.


def test_compile_preset_from_crossover_preview_manual_settings_end_to_end_sets_polarity_and_delay() -> None:
    topology = _topology()
    draft = research_design_draft(
        topology,
        _driver_research(frequency_hz=2500, way_count=2),
        manual_settings={
            "drivers": [],
            "crossover_candidates": [{
                "between_roles": ["woofer", "tweeter"],
                "frequency_hz": 2500,
                "filter_type": "Linkwitz-Riley",
                "slope_db_per_octave": 24,
                "confidence": "medium",
                "lower_polarity": "non-inverted",
                "upper_polarity": "inverted",
                "delay_ms": 0.15,
                "delay_target_role": "tweeter",
            }],
        },
        created_at="2026-07-11T12:00:00Z",
    )
    preview = build_crossover_preview(draft)

    preset, issues, _gates = preset_binding.compile_preset_from_crossover_preview(
        topology, preview
    )

    assert preset is not None, issues
    region = preset.crossover_regions[0]
    assert region.lower_polarity == "non-inverted"
    assert region.upper_polarity == "inverted"
    assert region.delay_ms == 0.15
    assert region.delay_target_driver == "tweeter"


def test_compile_preset_from_crossover_preview_manual_settings_reversed_between_roles_realigns_end_to_end() -> None:
    # The candidate declares its pair as [tweeter, woofer] -- reversed from
    # this topology's own (lower_role, upper_role)=(woofer, tweeter). The same
    # PHYSICAL role (tweeter) must end up inverted/delayed regardless of which
    # order the candidate (or a reversed research import) listed the pair in.
    topology = _topology()
    draft = research_design_draft(
        topology,
        _driver_research(frequency_hz=2500, way_count=2),
        manual_settings={
            "drivers": [],
            "crossover_candidates": [{
                "between_roles": ["tweeter", "woofer"],
                "frequency_hz": 2500,
                "filter_type": "Linkwitz-Riley",
                "slope_db_per_octave": 24,
                "confidence": "medium",
                # Describes the candidate's OWN between_roles[0]=tweeter.
                "lower_polarity": "inverted",
                # Describes the candidate's OWN between_roles[1]=woofer.
                "upper_polarity": "non-inverted",
                "delay_ms": 0.15,
                "delay_target_role": "tweeter",
            }],
        },
        created_at="2026-07-11T12:00:00Z",
    )
    preview = build_crossover_preview(draft)

    preset, issues, _gates = preset_binding.compile_preset_from_crossover_preview(
        topology, preview
    )

    assert preset is not None, issues
    region = preset.crossover_regions[0]
    assert region.lower_driver == "woofer"
    assert region.upper_driver == "tweeter"
    # Realigned to THIS function's (lower=woofer, upper=tweeter) convention:
    # tweeter is the physical role the candidate inverted/delayed, so it must
    # land on upper_polarity/delay here, not lower_polarity.
    assert region.lower_polarity == "non-inverted"
    assert region.upper_polarity == "inverted"
    assert region.delay_ms == 0.15
    assert region.delay_target_driver == "tweeter"
