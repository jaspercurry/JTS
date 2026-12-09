# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import pytest

from jasper.active_speaker.driver_protection import MAX_TEST_LEVEL_DBFS
from jasper.active_speaker.driver_protection import (
    LOW_LIMIT_DECLARED,
    LOW_LIMIT_STYLE_DEFAULT,
    derive_hf_measurement_ceiling_dbfs,
    driver_excitation_floor_hz,
    driver_protection_profile,
    format_low_limit,
    resolve_driver_low_limit,
)

# B&C's published minimum recommended crossover for the DE250 compression
# driver, and the compression_driver class default it sits below. The exact
# pair #2603 was filed on and #2874 finished.
DE250_LOW_LIMIT_HZ = 1600.0
COMPRESSION_DRIVER_CLASS_DEFAULT_HZ = 2000.0


# Style -> protective high-pass floor, pinned per driver style. A compression
# driver (JTS3 hardware: B&C DE250-8, punch #14) floors at 2000 Hz; every
# other declared style floors higher; an undeclared/unrecognised style keeps
# today's conservative 5000 Hz default. This is the table a mis-declared or
# never-declared style silently falls back to, so it is pinned in full rather
# than spot-checked.
@pytest.mark.parametrize(
    ("driver_style", "expected_floor_hz"),
    (
        ("compression_driver", 2000.0),
        ("horn_compression_driver", 2000.0),
        ("dome_tweeter", 3000.0),
        ("amt_tweeter", 3000.0),
        ("planar_tweeter", 3500.0),
        ("ribbon_tweeter", 5000.0),
        ("supertweeter", 8000.0),
        (None, 5000.0),
        ("", 5000.0),
        ("some_future_style_not_in_the_table", 5000.0),
    ),
)
def test_tweeter_style_high_pass_floor_table(
    driver_style: str | None, expected_floor_hz: float
) -> None:
    profile = driver_protection_profile("tweeter", driver_style=driver_style)

    assert profile.min_highpass_hz == expected_floor_hz


def test_undeclared_tweeter_style_keeps_conservative_floor_when_hardware_ceiling_is_lower() -> None:
    # JTS3 shape: a woofer/tweeter pair with a 4000 Hz hard code-policy
    # ceiling and a compression tweeter meant to cross around 1.8-2.5 kHz.
    # Before a style is declared, the driver reads as "unknown" and the
    # conservative 5000 Hz floor exceeds the 4000 Hz ceiling, so no coherent
    # crossover exists -- this is the exact deadlock the gap produced.
    undeclared = driver_protection_profile("tweeter", driver_style=None)
    assert undeclared.min_highpass_hz == 5000.0
    assert undeclared.min_highpass_hz > 4000.0  # hard ceiling in the JTS3 shape

    declared = driver_protection_profile("tweeter", driver_style="compression_driver")
    assert declared.min_highpass_hz == 2000.0
    assert declared.min_highpass_hz <= 4000.0


# --- derive_hf_measurement_ceiling_dbfs (W6.5 two-invariant protection model) -


# See ADR-0227 §9: no absolute dBFS hedge sits above the derivation. A
# -35.0 cap fails every case but sensitivity_relative_ceiling.
@pytest.mark.parametrize(
    ("lf_cap_dbfs", "sens_hf_db", "sens_lf_db", "expected_ceiling_dbfs"),
    (
        pytest.param(0.0, 108.5, 83.3, -25.2, id="datasheet_pair_full_scale_woofer"),
        pytest.param(-8.0, 108.5, 83.3, -33.2, id="operator_worked_example"),
        pytest.param(-30.0, 100.0, 84.0, -46.0, id="sensitivity_relative_ceiling"),
        pytest.param(-20.0, 90.0, 90.0, -20.0, id="zero_sensitivity_delta"),
    ),
)
def test_hf_measurement_ceiling_matches_worked_examples(
    lf_cap_dbfs, sens_hf_db, sens_lf_db, expected_ceiling_dbfs
) -> None:
    ceiling = derive_hf_measurement_ceiling_dbfs(
        declared_lf_driver_cap_dbfs=lf_cap_dbfs,
        sens_hf_db=sens_hf_db,
        sens_lf_db=sens_lf_db,
    )
    assert ceiling == pytest.approx(expected_ceiling_dbfs)


def test_ceiling_never_exceeds_the_lf_cap_less_the_sensitivity_delta() -> None:
    """The anti-runaway direction, over the whole realistic input envelope.

    The invariant that replaced the absolute hedge: a high-frequency driver is
    admitted at the ACOUSTIC level its low-frequency sibling is already
    admitted at, so its ceiling sits the full sensitivity delta below that
    sibling's own cap and can never be raised past it by the derivation.
    """

    for lf_cap in (0.0, -8.0, -20.0, -30.0, -55.0):
        for sens_hf, sens_lf in (
            (108.5, 83.3),
            (100.0, 84.0),
            (89.2, 88.5),
            (90.0, 90.0),
        ):
            ceiling = derive_hf_measurement_ceiling_dbfs(
                declared_lf_driver_cap_dbfs=lf_cap,
                sens_hf_db=sens_hf,
                sens_lf_db=sens_lf,
            )
            assert ceiling <= lf_cap - (sens_hf - sens_lf) + 1e-9
            # A real pair has the more sensitive driver on top, so the ceiling
            # also stays at or below the sibling's own cap.
            assert ceiling <= lf_cap + 1e-9


def test_negative_delta_runs_out_of_headroom_at_the_global_test_ceiling() -> None:
    """A NEGATIVE sensitivity delta is legitimate, and the clamp is where it
    runs out of digital headroom — not an error stop.

    A high-sensitivity pro woofer (~97 dB) under a modest dome tweeter
    (~90 dB) gives delta = −7. The arithmetic correctly asks for MORE digital
    level than the woofer's own cap, because the quieter tweeter needs it to
    reach the same SPL: 0.0 − (−7) = +7 dBFS. Full scale is simply where that
    request runs out.

    Still safe by the derivation's own argument, which is why no hedge is
    wanted here: at the clamped 0 dBFS this tweeter makes ~90 dB while the
    already-admitted woofer at ITS 0 dBFS cap makes ~97 dB — acoustically
    quieter than something the ledger already permits.
    """

    ceiling = derive_hf_measurement_ceiling_dbfs(
        declared_lf_driver_cap_dbfs=0.0,
        sens_hf_db=90.0,
        sens_lf_db=97.0,
    )
    assert ceiling == pytest.approx(MAX_TEST_LEVEL_DBFS)
    assert ceiling == pytest.approx(0.0)


def test_a_swapped_declaration_is_not_caught_by_the_ledger() -> None:
    """The residual the retirement leaves, pinned so it cannot be forgotten.

    Sensitivities carry no plausibility validation, so swapping the two rows
    of a real JTS3-shaped declaration (108.5 tweeter / 83.3 woofer typed the
    wrong way round) presents delta = −25.2 for a driver that is genuinely
    25.2 dB MORE sensitive. The derivation cannot tell, and the ceiling lands
    at full scale — where the retired −35 dBFS hedge used to clamp it by
    accident.

    This is deliberately NOT fixed by refusing to derive on delta <= 0: the
    test above shows that same shape is a legitimate pro-woofer configuration.
    The two derive the SAME ceiling — both ask for more than full scale, both
    clamp to ``MAX_TEST_LEVEL_DBFS`` — so they are 0.0 dB apart and no constant
    here can separate them even in principle. Nor can a backstop be parked just
    under full scale: an ordinary CORRECT coax (88.5 woofer / 89.2 tweeter)
    derives −0.70, so that regime is where correct hardware already lives.
    Validating the declaration is the fix -- tracked as issue #2765, and it
    needs no invented anchor because the preset already ships the woofer's own
    ``sensitivity_db``. Pinned as the honest current behaviour so a reader is
    never surprised by it.
    """

    swapped = derive_hf_measurement_ceiling_dbfs(
        declared_lf_driver_cap_dbfs=0.0,
        sens_hf_db=83.3,
        sens_lf_db=108.5,
    )
    assert swapped == pytest.approx(MAX_TEST_LEVEL_DBFS)
    # 35 dB louder than the retired hedge would have allowed, on a declaration
    # that is simply wrong. The ledger is not what catches this.
    assert swapped - (-35.0) == pytest.approx(35.0)


def test_the_low_limit_resolver_order() -> None:
    """Declared wins; absent falls back; a role with no anchor has no floor."""

    declared = resolve_driver_low_limit(
        {"recommended_highpass_hz": DE250_LOW_LIMIT_HZ},
        role="tweeter",
        driver_style="compression_driver",
    )
    assert declared is not None
    assert declared.frequency_hz == DE250_LOW_LIMIT_HZ
    assert declared.provenance == LOW_LIMIT_DECLARED
    assert format_low_limit(declared) == "1600 Hz (manufacturer declared)"

    fallback = resolve_driver_low_limit(
        {}, role="tweeter", driver_style="compression_driver"
    )
    assert fallback is not None
    assert fallback.frequency_hz == COMPRESSION_DRIVER_CLASS_DEFAULT_HZ
    assert fallback.provenance == LOW_LIMIT_STYLE_DEFAULT
    assert format_low_limit(fallback) == "2000 Hz (class fallback; nothing declared)"

    # No style anchor exists for a low-frequency role, and inventing one is the
    # nanny behaviour the never-nanny ruling excludes.
    assert resolve_driver_low_limit({}, role="woofer") is None


# --- the full_range (way-1) protection class --------------------------------


_BAND = {"measurement_band_hz": [40.0, 15000.0]}


@pytest.mark.parametrize(
    "driver, expected",
    [
        pytest.param(
            {"recommended_highpass_hz": 80.0, **_BAND}, 80.0, id="declared_owner",
        ),
        pytest.param(
            {"measurement_band_hz": [60.0, 15000.0]}, 60.0, id="the_band_low_edge",
        ),
        pytest.param({"model": "Example"}, None, id="nothing_declared_is_no_floor"),
    ],
)
def test_the_excitation_floor_reads_the_declaration_and_never_invents_one(
    driver, expected
) -> None:
    """The class table is deliberately not consulted: the frequency a driver may
    be DRIVEN to is a question only a declaration answers."""
    assert driver_excitation_floor_hz(driver) == expected


def test_full_range_shares_its_ceiling_and_floor_test_duration_with_tweeter() -> None:
    """A single amp channel is at least as fragile as the tweeter it may drive
    -- the two classes share one figure on each axis, not independent ones."""
    full_range = driver_protection_profile("full_range", declared_floor_hz=60.0)
    tweeter = driver_protection_profile("tweeter", driver_style="dome_tweeter")

    assert full_range.max_auto_level_dbfs == tweeter.max_auto_level_dbfs
    assert full_range.floor_test_duration_ms == tweeter.floor_test_duration_ms
