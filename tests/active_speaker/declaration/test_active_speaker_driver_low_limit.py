# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""A driver's low limit has exactly one declared owner."""

from __future__ import annotations

import json
import pytest

from jasper.active_speaker.declaration.draft import load_design_draft, save_design_draft
from jasper.active_speaker.declaration.driver_protection import (
    LOW_LIMIT_DECLARED,
    LOW_LIMIT_PLAUSIBILITY_FACTOR,
    LOW_LIMIT_STYLE_DEFAULT,
    PROTECTION_SLOPE_FLOOR_DB_PER_OCTAVE,
    apply_driver_low_limit,
    declared_protection_highpass_floor_hz,
    driver_low_limit_plausibility_band_hz,
    driver_low_limit_plausible,
    driver_protection_profile,
    resolve_driver_low_limit,
)
from jasper.active_speaker.declaration.driver_safety import DriverSafetyProfileError, build_driver_research_context
from tests.active_speaker_fixtures import mono_output_topology
from tests.active_speaker.declaration.test_active_speaker_driver_safety import _manual_settings, _operator_inputs, _research_result

# The B&C DE250 datasheet: 1.6 kHz recommended crossover with a "12 dB/oct. or higher slope
# high-pass filter", and a 1.0-18.0 kHz range. No source that was checked publishes 2000 Hz.
DE250_LOW_LIMIT_HZ = 1600.0
DE250_PUBLISHED_SLOPE_DB_PER_OCTAVE = 12.0
DE250_PUBLISHED_RANGE_HZ = [1000.0, 18000.0]

#: Every field that the low limit owns.
DERIVED_FIELDS = (
    "hard_excitation_band_hz",
    "measurement_band_hz",
    "required_protection_filters",
)


def _de250(**overrides) -> dict:
    driver = {
        "role": "tweeter",
        "model": "DE250",
        "recommended_highpass_hz": DE250_LOW_LIMIT_HZ,
        "recommended_highpass_slope_db_per_octave": DE250_PUBLISHED_SLOPE_DB_PER_OCTAVE,
        "hard_excitation_band_hz": [DE250_LOW_LIMIT_HZ, 20000.0],
        "measurement_band_hz": list(DE250_PUBLISHED_RANGE_HZ),
    }
    driver.update(overrides)
    return driver


def _derived(driver: dict, *, style: str = "compression_driver") -> dict:
    return apply_driver_low_limit(driver, role="tweeter", driver_style=style)


def _highpass(driver: dict) -> dict:
    return next(
        item
        for item in driver["required_protection_filters"]
        if item["kind"] == "highpass"
    )


def test_the_owner_is_the_declared_minimum_recommended_crossover() -> None:
    limit = resolve_driver_low_limit(
        _de250(), role="tweeter", driver_style="compression_driver"
    )
    assert limit is not None
    assert limit.frequency_hz == DE250_LOW_LIMIT_HZ
    assert limit.slope_db_per_octave == DE250_PUBLISHED_SLOPE_DB_PER_OCTAVE
    assert limit.provenance == LOW_LIMIT_DECLARED


@pytest.mark.parametrize("mutated_hz", [1250.0, 1600.0, 2500.0, 3000.0])
def test_every_derived_field_moves_with_the_owner(mutated_hz: float) -> None:
    derived = _derived(_de250(recommended_highpass_hz=mutated_hz))

    assert derived["hard_excitation_band_hz"][0] == mutated_hz
    assert _highpass(derived)["cutoff_hz"] == mutated_hz
    assert declared_protection_highpass_floor_hz(derived) == mutated_hz
    # The analysis window is a separate published fact. It is clamped up into the allowed band,
    # never taken below the frequency that the driver may not be excited under.
    assert derived["measurement_band_hz"][0] == max(
        DE250_PUBLISHED_RANGE_HZ[0], mutated_hz
    )
    assert derived["measurement_band_hz"][1] == DE250_PUBLISHED_RANGE_HZ[1]


def test_the_de250_stores_the_two_facts_apart() -> None:
    """The 1.0-18 kHz response range is not a low limit."""
    derived = _derived(_de250())
    assert derived["recommended_highpass_hz"] == 1600.0
    assert derived["measurement_band_hz"] == [1600.0, 18000.0]
    assert derived["hard_excitation_band_hz"] == [1600.0, 20000.0]


def test_the_projection_touches_exactly_the_fields_the_low_limit_owns() -> None:
    """Another moved field would have a second writer."""
    before = _de250()
    after = _derived(before)
    moved = {key for key in after if key not in before or after[key] != before[key]}
    owner_fields = {
        "recommended_highpass_hz",
        "recommended_highpass_slope_db_per_octave",
    }
    assert moved <= set(DERIVED_FIELDS) | owner_fields, moved


def test_the_projection_is_idempotent() -> None:
    """The safety profile's shape validator derives again, and refuses a hand-edited artifact."""
    once = _derived(_de250())
    assert _derived(once) == once


def test_the_published_slope_survives_and_the_requirement_is_computed() -> None:
    """The declaration holds what the manufacturer printed. The commissioning margin is computed,
    and is never written back into it."""
    derived = _derived(_de250())
    assert (
        derived["recommended_highpass_slope_db_per_octave"]
        == DE250_PUBLISHED_SLOPE_DB_PER_OCTAVE
    )
    assert (
        _highpass(derived)["minimum_slope_db_per_octave"]
        == PROTECTION_SLOPE_FLOOR_DB_PER_OCTAVE
    )


def test_a_published_slope_steeper_than_the_floor_wins() -> None:
    derived = _derived(_de250(recommended_highpass_slope_db_per_octave=36.0))
    assert _highpass(derived)["minimum_slope_db_per_octave"] == 36.0


def test_an_unpublished_slope_is_not_invented_on_the_declaration() -> None:
    """BMS's 4590 prints a recommended crossover without a slope."""
    driver = _de250()
    driver.pop("recommended_highpass_slope_db_per_octave")
    limit = resolve_driver_low_limit(
        driver, role="tweeter", driver_style="compression_driver"
    )
    assert limit is not None
    assert limit.slope_db_per_octave is None
    assert limit.derived_protection_slope_db_per_octave == PROTECTION_SLOPE_FLOOR_DB_PER_OCTAVE

    derived = _derived(driver)
    assert "recommended_highpass_slope_db_per_octave" not in derived
    assert (
        _highpass(derived)["minimum_slope_db_per_octave"]
        == PROTECTION_SLOPE_FLOOR_DB_PER_OCTAVE
    )


@pytest.mark.parametrize("source", ["manual_settings", "driver_research"])
def test_a_stored_high_pass_without_its_owner_refuses(tmp_path, source: str) -> None:
    """See #2902."""
    topology = mono_output_topology(card_id=None)
    path = tmp_path / "draft.json"
    save_design_draft(topology, manual_settings=_manual_settings(), operator_inputs=_operator_inputs(), path=path,
                      driver_research=_research_result(build_driver_research_context(topology, _operator_inputs())))
    stored = json.loads(path.read_text())
    tweeter = stored[source]["drivers"][1]
    del tweeter["recommended_highpass_hz"], tweeter["recommended_highpass_slope_db_per_octave"]
    tweeter["required_protection_filters"] = [
        {"kind": "highpass", "cutoff_hz": 5000.0, "minimum_slope_db_per_octave": 24.0},
    ]
    path.write_text(json.dumps(stored))

    with pytest.raises(DriverSafetyProfileError) as caught:
        load_design_draft(path, topology=topology)
    assert caught.value.code == "recommended_highpass_missing"


def test_a_declared_owner_outranks_a_stale_stored_highpass() -> None:
    stale = _de250(
        required_protection_filters=[
            {
                "kind": "highpass",
                "cutoff_hz": 2000.0,
                "minimum_slope_db_per_octave": 24.0,
                "family_or_equivalent": "equivalent_or_steeper",
            }
        ],
    )
    assert _highpass(_derived(stale))["cutoff_hz"] == DE250_LOW_LIMIT_HZ


def test_a_declared_lowpass_requirement_is_preserved() -> None:
    """A mid's upper limit is a different fact with a different owner."""
    mid = {
        "role": "mid",
        "recommended_highpass_hz": 500.0,
        "hard_excitation_band_hz": [500.0, 6000.0],
        "measurement_band_hz": [500.0, 5000.0],
        "required_protection_filters": [
            {
                "kind": "lowpass",
                "cutoff_hz": 3000.0,
                "minimum_slope_db_per_octave": 24.0,
                "family_or_equivalent": "equivalent_or_steeper",
            }
        ],
    }
    derived = apply_driver_low_limit(mid, role="mid", driver_style=None)
    kinds = {item["kind"]: item for item in derived["required_protection_filters"]}
    assert kinds["lowpass"]["cutoff_hz"] == 3000.0
    assert kinds["highpass"]["cutoff_hz"] == 500.0


def test_the_style_default_answers_an_absent_owner() -> None:
    """Research may answer "absent". The figure is then labelled a code default, never a datasheet
    fact."""
    absent = {
        "role": "tweeter",
        "hard_excitation_band_hz": [3000.0, 20000.0],
        "measurement_band_hz": [3000.0, 20000.0],
    }
    limit = resolve_driver_low_limit(
        absent, role="tweeter", driver_style="dome_tweeter"
    )
    assert limit is not None
    assert limit.provenance == LOW_LIMIT_STYLE_DEFAULT
    assert limit.frequency_hz == 3000.0
    assert limit.slope_db_per_octave is None


def test_a_code_default_may_unblock_but_never_refuses() -> None:
    absent = {
        "role": "tweeter",
        "hard_excitation_band_hz": [3000.0, 20000.0],
        "measurement_band_hz": [3000.0, 20000.0],
    }
    derived = apply_driver_low_limit(absent, role="tweeter", driver_style="dome_tweeter")
    assert derived == absent
    assert declared_protection_highpass_floor_hz(derived) is None


def test_a_sourced_figure_below_the_style_default_wins() -> None:
    """1600 Hz is below the 2000 Hz class default, and is used because B&C published it."""
    anchor = driver_protection_profile(
        "tweeter", driver_style="compression_driver"
    ).min_highpass_hz
    assert anchor is not None and DE250_LOW_LIMIT_HZ < anchor
    assert driver_low_limit_plausible(
        DE250_LOW_LIMIT_HZ, role="tweeter", driver_style="compression_driver"
    )
    assert _highpass(_derived(_de250()))["cutoff_hz"] == DE250_LOW_LIMIT_HZ


def test_the_plausibility_band_is_anchored_on_the_style_default() -> None:
    anchor = driver_protection_profile(
        "tweeter", driver_style="compression_driver"
    ).min_highpass_hz
    assert anchor is not None
    band = driver_low_limit_plausibility_band_hz(
        "tweeter", driver_style="compression_driver"
    )
    assert band == (
        anchor / LOW_LIMIT_PLAUSIBILITY_FACTOR,
        anchor * LOW_LIMIT_PLAUSIBILITY_FACTOR,
    )


@pytest.mark.parametrize(
    "frequency_hz, plausible",
    [
        (499.0, False),
        (500.0, True),  # the low edge, inclusive
        (800.0, True),  # a real large-format compression-driver datasheet
        (1600.0, True),  # the DE250
        (8000.0, True),  # the high edge, inclusive
        (8001.0, False),
        (200.0, False),
    ],
)
def test_plausibility_refuses_only_garbage(frequency_hz: float, plausible: bool) -> None:
    """The band catches garbage: a transposed digit, or a woofer's number in a tweeter row. It does
    not judge a published number."""
    assert (
        driver_low_limit_plausible(
            frequency_hz, role="tweeter", driver_style="compression_driver"
        )
        is plausible
    )


def test_a_role_with_no_style_anchor_has_no_plausibility_bound() -> None:
    """Every low-frequency role: we cannot justify a bound."""
    assert driver_low_limit_plausibility_band_hz("woofer") is None
    assert driver_low_limit_plausible(12.0, role="woofer") is True


def test_a_woofer_with_nothing_declared_has_no_low_limit() -> None:
    woofer = {
        "role": "woofer",
        "hard_excitation_band_hz": [25.0, 5000.0],
        "measurement_band_hz": [35.0, 4500.0],
        "required_protection_filters": [
            {
                "kind": "lowpass",
                "cutoff_hz": 3000.0,
                "minimum_slope_db_per_octave": 24.0,
                "family_or_equivalent": "equivalent_or_steeper",
            }
        ],
    }
    assert resolve_driver_low_limit(woofer, role="woofer") is None
    assert apply_driver_low_limit(woofer, role="woofer") == woofer


def test_a_low_limit_above_its_own_band_ceiling_leaves_the_band_alone() -> None:
    """A stamp would invert the range, and normalisation would refuse it with an unrelated message."""
    broken = _de250(
        recommended_highpass_hz=25000.0,
        hard_excitation_band_hz=[1600.0, 20000.0],
        measurement_band_hz=[1000.0, 18000.0],
    )
    derived = _derived(broken)
    assert derived["hard_excitation_band_hz"] == [1600.0, 20000.0]
    assert derived["measurement_band_hz"] == [1000.0, 18000.0]
