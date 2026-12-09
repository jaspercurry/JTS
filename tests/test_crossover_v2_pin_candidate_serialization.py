# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Issue #2291 Phase 0 — preserved-behavior pins for candidate serialization.
"""

from __future__ import annotations

import copy
import json

import pytest

from jasper.active_speaker.measured_crossover_candidate import (
    MeasuredCrossoverAlignment,
    MeasuredCrossoverCandidate,
)
from jasper.active_speaker.profile import ActiveSpeakerPreset

from tests.test_active_speaker_profile import _three_way_preset, _two_way_preset

# The jts3 run's numbers, so a reader can trace each one back to the incident.
JTS3_CONFIGURED_FC_HZ = 2000.0
JTS3_SELECTED_FC_HZ = 1648.7
JTS3_TWEETER_TRIM_DB = -13.01298


def _preset(*, fc_hz: float = JTS3_SELECTED_FC_HZ, **region: object) -> ActiveSpeakerPreset:
    """A two-way preset whose single crossover region can be varied by field."""

    raw = copy.deepcopy(_two_way_preset())
    raw["crossover_regions"][0]["fc_hz"] = fc_hz
    raw["crossover_regions"][0].update(region)
    return ActiveSpeakerPreset.from_mapping(raw)


def _candidate(
    preset: ActiveSpeakerPreset | None = None, **kwargs: object
) -> MeasuredCrossoverCandidate:
    return MeasuredCrossoverCandidate(
        program_id="prog-abc123",
        analysis={"drift_ppm": 12.5, "sweeps": ["w", "t", "w"]},
        source_preset=preset if preset is not None else _preset(),
        role_attenuations_db={"woofer": 0.0, "tweeter": JTS3_TWEETER_TRIM_DB},
        **kwargs,
    )


def _fully_populated() -> MeasuredCrossoverCandidate:
    """The shape a real session emits: every optional field carries data.
    """

    return _candidate(
        alignment=MeasuredCrossoverAlignment(
            delay_us=245.8, delay_role="tweeter", polarity="invert"
        ),
        linearization={
            "woofer": {
                "filters": [
                    {"f_hz": 347.0, "gain_db": 4.789, "q": 2.0},
                    {"f_hz": 976.0, "gain_db": -6.382, "q": 3.0},
                ],
                "fit_band_hz": [200.0, 1648.7],
                "mic_tier": "reference",
                "n_repeats": 3,
            },
            "tweeter": {"filters": [], "fit_band_hz": [1648.7, 16000.0]},
        },
        exclusion_evidence={
            "intervals_hz": [[4000.0, 5600.0]],
            "n_positions": 6,
            "band_spread": {"1000": 1.4, "2000": 2.1},
        },
    )


# --- gap 1: source_preset (and therefore the crossover section) is identity ---


def test_the_fingerprint_moves_when_the_candidates_crossover_section_moves():
    """#2291's headline identity claim, at the candidate boundary.
    """

    selected = _candidate(_preset(fc_hz=JTS3_SELECTED_FC_HZ))
    configured = _candidate(_preset(fc_hz=JTS3_CONFIGURED_FC_HZ))

    # The two candidates are identical in every other respect — so the
    # fingerprint difference below can only come from the section.
    assert selected.program_id == configured.program_id
    assert selected.analysis == configured.analysis
    assert selected.role_attenuations_db == configured.role_attenuations_db
    assert selected.alignment == configured.alignment
    selected_preset = selected.source_preset.to_dict()
    configured_preset = configured.source_preset.to_dict()
    assert {
        key: value
        for key, value in selected_preset.items()
        if key != "crossover_regions"
    } == {
        key: value
        for key, value in configured_preset.items()
        if key != "crossover_regions"
    }

    assert selected.fingerprint != configured.fingerprint


@pytest.mark.parametrize(
    "region_change",
    [
        pytest.param({"order": 2}, id="filter_order"),
        pytest.param({"upper_polarity": "inverted"}, id="upper_polarity"),
        pytest.param({"delay_target_driver": "tweeter"}, id="delay_target_driver"),
    ],
)
def test_the_fingerprint_moves_when_any_other_committed_section_field_moves(
    region_change: dict[str, object],
):
    """``fc_hz`` is not a special case — the whole section is committed.
    """

    base = _candidate()
    changed = _candidate(_preset(**region_change))

    assert base.source_preset.to_dict() != changed.source_preset.to_dict()
    assert base.fingerprint != changed.fingerprint


# --- gap 2 + 3: the round trip a real apply performs -------------------------


def test_a_fully_populated_candidate_round_trips_through_from_mapping():
    """Every optional field carries data at once, not one at a time.
    """

    candidate = _fully_populated()

    reopened = MeasuredCrossoverCandidate.from_mapping(candidate.to_dict())

    assert reopened.fingerprint == candidate.fingerprint
    assert reopened.to_dict() == candidate.to_dict()
    # Field-by-field, so a round trip that silently dropped one optional field
    # and still matched on the others names the field that went missing.
    assert reopened.program_id == candidate.program_id
    assert reopened.analysis == candidate.analysis
    assert reopened.source_preset.to_dict() == candidate.source_preset.to_dict()
    assert reopened.role_attenuations_db == candidate.role_attenuations_db
    assert reopened.alignment.to_dict() == candidate.alignment.to_dict()
    assert reopened.linearization == candidate.linearization
    assert reopened.exclusion_evidence == candidate.exclusion_evidence


def test_a_fully_populated_candidate_round_trips_through_real_json_text():
    """The live apply path's own boundary: ``json.dumps`` → ``json.loads``.
    """

    candidate = _fully_populated()

    decoded = json.loads(json.dumps(candidate.to_dict()))
    reopened = MeasuredCrossoverCandidate.from_mapping(decoded)

    assert reopened.fingerprint == candidate.fingerprint
    assert reopened.to_dict() == candidate.to_dict()
    # The two numbers the incident turns on survive the text boundary exactly.
    assert reopened.role_attenuations_db["tweeter"] == JTS3_TWEETER_TRIM_DB
    assert (
        reopened.source_preset.crossover_regions[0].fc_hz == JTS3_SELECTED_FC_HZ
    )


def test_a_three_way_candidates_two_sections_both_survive_the_round_trip():
    """"Crossover sections", plural — the case the fixtures never build.
    """

    preset = ActiveSpeakerPreset.from_mapping(copy.deepcopy(_three_way_preset()))
    assert len(preset.crossover_regions) == 2, "the fixture must be multi-section"

    candidate = MeasuredCrossoverCandidate(
        program_id="prog-three-way",
        analysis={"drift_ppm": 12.5},
        source_preset=preset,
        role_attenuations_db={"woofer": 0.0, "mid": -1.25, "tweeter": -6.713},
        alignment=MeasuredCrossoverAlignment(
            delay_us=245.8, delay_role="tweeter", polarity="invert"
        ),
    )

    reopened = MeasuredCrossoverCandidate.from_mapping(
        json.loads(json.dumps(candidate.to_dict()))
    )

    assert reopened.fingerprint == candidate.fingerprint
    assert reopened.to_dict() == candidate.to_dict()
    # Both sections, in order, with their own corner frequencies.
    assert [r.id for r in reopened.source_preset.crossover_regions] == [
        r.id for r in preset.crossover_regions
    ]
    assert [r.fc_hz for r in reopened.source_preset.crossover_regions] == [
        r.fc_hz for r in preset.crossover_regions
    ]
    # All three trims, not just the outer pair.
    assert reopened.role_attenuations_db == {
        "woofer": 0.0, "mid": -1.25, "tweeter": -6.713,
    }


# ``delay_role``'s isolated fingerprint sensitivity was considered here and
# deliberately NOT added. It is the one alignment sub-field without its own
# "only this differs" test, but no mutation isolates it: ``to_dict()`` is
# built from ``_core()``, so anything that drops ``delay_role`` from the
# fingerprint also drops it from the persisted shape, and
# ``test_empty_linearization_is_omitted_from_the_fingerprinted_core`` — which
# hand-builds the whole expected ``_core()`` — already fails on that. A test
# that cannot fail where the suite would not is coverage theatre.
