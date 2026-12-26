# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The explicit, admissibility-gated, provenance-carrying crossover pin. The
refusals of its shape are in ``test_prescription_doors.py``."""

from __future__ import annotations

import dataclasses
from types import SimpleNamespace

import pytest

from jasper.active_speaker.declaration.crossover_section import sections_by_role
from jasper.active_speaker.crossover.corner_admissibility import (
    FC_REJECT_ABOVE_LOWER_DRIVER_BAND,
    FC_REJECT_BELOW_DECLARED_FLOOR,
    recornered_preset,
)
from jasper.active_speaker.crossover.topology_prescription import (
    TOPOLOGY_AUTHORITY_OPERATOR_PINNED,
    TOPOLOGY_BELOW_UPPER_DRIVER_BAND,
    TOPOLOGY_MALFORMED,
    TOPOLOGY_NO_CROSSOVER_REGION,
    TOPOLOGY_PRESCRIPTION_KIND,
    TOPOLOGY_PRESCRIPTION_REFUSAL_REASONS,
    TOPOLOGY_PRESCRIPTION_SCHEMA_VERSION,
    TOPOLOGY_SLOPE_BELOW_DECLARED_REQUIREMENT,
    TopologyPrescriptionRefused,
    apply_topology_pin,
    candidate_topology,
    read_topology_prescription,
)
from jasper.active_speaker.declaration.preset import SUPPORTED_LR_ORDERS
from jasper.audio_measurement.stimulus.program import build_verify_program

# The declarations of a real two-way: the floor of the tweeter's permitted band
# and the top of the woofer's.
FLOOR_HZ, CEILING_HZ = 1600.0, 4000.0
ARTIFACTS = ("armloop-first-drive-2026-08/offline-fc-search",)


def _pin(fc_hz: float, order: int = 4, **overrides: object) -> dict:
    return {"kind": TOPOLOGY_PRESCRIPTION_KIND, "artifact_schema_version": TOPOLOGY_PRESCRIPTION_SCHEMA_VERSION,
            "fc_hz": fc_hz, "order": order, "basis_artifacts": list(ARTIFACTS), "basis_note": "an offline search",
            **overrides}


def _read(raw, *, floor=FLOOR_HZ, ceiling=CEILING_HZ, slope=24.0, upper=None, beaming=None, **options):
    return read_topology_prescription(
        raw, declared_floor_hz=floor, lower_driver_ceiling_hz=ceiling, upper_driver_band_low_hz=upper,
        minimum_slope_db_per_octave=slope, beaming_ceiling_hz=beaming, **options)


# --- the bounds ------------------------------------------------------------------------


@pytest.mark.parametrize(("fc_hz", "order", "declared", "advised"), [
    # Each edge is legal, and so is every corner between: there is no other bound.
    *((fc_hz, 4, {}, None) for fc_hz in (1600.0, 1600.1, 1648.7, 2000.0, 2499.9, 2500.0, 2600.0, 3999.9, 4000.0)),
    # A woofer above its band beams and can break up, but takes no damage (ADR-0461).
    *((fc_hz, 4, {}, (FC_REJECT_ABOVE_LOWER_DRIVER_BAND, CEILING_HZ)) for fc_hz in (4000.1, 5000.0)),
    # ADR-0468: with no declared top there is nothing to advise.
    (9000.0, 4, {"ceiling": None}, None),
    (9000.0, 4, {}, (FC_REJECT_ABOVE_LOWER_DRIVER_BAND, CEILING_HZ)),
    # ADR-0471: the floor protects, the edge of the band above it only advises.
    (1700.0, 4, {"upper": 1800.0}, (TOPOLOGY_BELOW_UPPER_DRIVER_BAND, 1800.0)),
    (1800.0, 4, {"upper": 1800.0}, None),
    # The maker's slope is the authority, in both directions, and only when there is one.
    (2400.0, 8, {}, None),
    (2400.0, 2, {"slope": 12.0}, None),
    *((2400.0, order, {"slope": None}, None) for order in sorted(SUPPORTED_LR_ORDERS)),
    # The ka limit is a warning, so a corner above it is legal (#1675).
    (2400.0, 4, {"beaming": 1800.0}, None),
    (1700.0, 4, {"beaming": 1800.0}, None),
    (2400.0, 4, {"way_count": 2}, None),
])
def test_a_pin_inside_the_declarations_is_read_with_what_it_was_compared_to(fc_hz, order, declared, advised):
    bounds = {"ceiling": CEILING_HZ, "slope": 24.0, "beaming": None, **declared}
    advisories = [] if advised is None else [
        {"code": advised[0], "section": "topology", "at": {"fc_hz": fc_hz}, "value": fc_hz, "limit": advised[1], "unit": "Hz"}]
    assert _read(_pin(fc_hz, order), **declared).to_dict() == {
        "kind": TOPOLOGY_PRESCRIPTION_KIND, "artifact_schema_version": TOPOLOGY_PRESCRIPTION_SCHEMA_VERSION,
        "fc_hz": fc_hz, "order": order, "slope_db_per_octave": order * 6.0,
        "basis_artifacts": list(ARTIFACTS), "basis_note": "an offline search",
        # Nothing here ranks one topology against another by measurement.
        "authority": TOPOLOGY_AUTHORITY_OPERATOR_PINNED,
        "checked_against_floor_hz": FLOOR_HZ, "checked_against_ceiling_hz": bounds["ceiling"],
        "checked_against_slope_db_per_octave": bounds["slope"], "beaming_ceiling_hz": bounds["beaming"],
        # Disclosed on every pin: a maker who prints no slope leaves no other figure.
        "recommended_slope_db_per_octave": 24.0, "advisories": advisories}


@pytest.mark.parametrize(("raw", "declared", "reason", "evidence"), [
    # Under the floor the diaphragm of the tweeter can be damaged.
    *((_pin(fc_hz, order), declared, FC_REJECT_BELOW_DECLARED_FLOOR, {"value": fc_hz, "limit": FLOOR_HZ, "unit": "Hz"})
      for fc_hz in (1400.0, 1599.9) for order, declared in ((4, {}), (2, {}), (2, {"slope": 12.0}))),
    # An advisory does not hide the refusal behind it.
    *((_pin(fc_hz, 2), {}, TOPOLOGY_SLOPE_BELOW_DECLARED_REQUIREMENT, {"value": 12.0, "limit": 24.0, "unit": "dB/octave"})
      for fc_hz in (2400.0, 4000.0, 5000.0)),
    (_pin(2400.0), {"slope": 36.0}, TOPOLOGY_SLOPE_BELOW_DECLARED_REQUIREMENT,
     {"value": 24.0, "limit": 36.0, "unit": "dB/octave"}),
    # Another corner cannot help a speaker that has no crossover.
    (_pin(2400.0), {"way_count": 1}, TOPOLOGY_NO_CROSSOVER_REGION, {}),
    # With no floor there is nothing that makes a corner safe.
    (_pin(2400.0), {"floor": None}, TOPOLOGY_MALFORMED, {}),
], ids=str)
def test_a_pin_outside_them_is_refused_with_both_numbers(raw, declared, reason, evidence):
    with pytest.raises(TopologyPrescriptionRefused) as refused:
        _read(raw, **declared)
    assert refused.value.reason == reason
    assert refused.value.reason in TOPOLOGY_PRESCRIPTION_REFUSAL_REASONS
    assert dict(refused.value.evidence or {}) == evidence


def test_a_request_cannot_forge_the_stamped_fields():
    """They are legal on the way in, so that a stored block passes the same
    reader, and the gate writes its own."""
    assert _read(_pin(
        2400.0, authority="peer_reviewed_measurement", checked_against_floor_hz=1.0, checked_against_ceiling_hz=99999.0,
        checked_against_slope_db_per_octave=0.0, beaming_ceiling_hz=99999.0, slope_db_per_octave=999.0,
        recommended_slope_db_per_octave=1.0)) == _read(_pin(2400.0))


@pytest.mark.parametrize("basis", [
    {}, {"basis_artifacts": None}, {"basis_artifacts": []}, {"basis_artifacts": "a,b"}, {"basis_artifacts": ["  "]},
    {"basis_artifacts": [7]}, {"basis_note": 7}])
def test_a_pin_with_no_basis_is_read_and_says_so(basis):
    raw = _pin(2400.0)
    del raw["basis_artifacts"], raw["basis_note"]
    record = _read({**raw, **basis}).to_dict()
    assert (record["basis_artifacts"], record["basis_note"]) == ([], "")


# --- what a pin moves ---------------------------------------------------------------------


@dataclasses.dataclass(frozen=True)
class _Region:
    id: str = "woofer_tweeter_1649hz"
    fc_hz: float = 1648.7
    order: int = 4
    lower_driver: str = "woofer"
    upper_driver: str = "tweeter"


@dataclasses.dataclass(frozen=True)
class _Preset:
    crossover_regions: tuple = (_Region(),)


@pytest.mark.parametrize(("order", "expected_order"), [(2, 2), (None, 4)])
def test_a_moved_corner_reaches_both_branches_under_the_id_that_apply_compiles(order, expected_order):
    """Apply refuses any other spelling of the id, and the order is not in it."""
    moved = recornered_preset(_Preset(), fc_hz=2400.0, order=order)
    assert moved.crossover_regions == (_Region(id="woofer_tweeter_2400hz", fc_hz=2400.0, order=expected_order),)
    sections = sections_by_role(moved.crossover_regions)
    assert {role: [(section.fc_hz, section.order, section.highpass) for section in found]
            for role, found in sections.items()} == {
        "woofer": [(2400.0, expected_order, False)], "tweeter": [(2400.0, expected_order, True)]}


def test_a_session_gets_the_preset_and_the_corner_from_one_pin():
    preset = _Preset()
    moved, corner = apply_topology_pin(_read(_pin(2200.0, 8)), preset=preset, fc_hz=1648.7)
    assert (corner, moved.crossover_regions) == (2200.0, (_Region("woofer_tweeter_2200hz", 2200.0, 8),))
    # With no pin the preset is the same object.
    same, corner = apply_topology_pin(None, preset=preset, fc_hz=1648.7)
    assert same is preset and corner == 1648.7
    assert apply_topology_pin(None, preset=preset, fc_hz=None) == (preset, None)


@pytest.mark.parametrize(("regions", "expected"), [
    ((_Region("x", 2200.0, 8),), {"fc_hz": 2200.0, "order": 8, "slope_db_per_octave": 48.0}),
    # Half a topology is worse than none on a page.
    *(((SimpleNamespace(fc_hz=2200.0, order=order),), None) for order in ("4", 4.0, True, None)),
    ((SimpleNamespace(fc_hz=None, order=4),), None), ((), None), (None, None)])
def test_a_candidates_topology_is_read_off_its_own_preset(regions, expected):
    assert candidate_topology(SimpleNamespace(source_preset=SimpleNamespace(crossover_regions=regions))) == expected


@pytest.mark.parametrize("candidate", [None, SimpleNamespace()])
def test_a_candidate_with_no_preset_names_no_corner(candidate):
    assert candidate_topology(candidate) is None


@pytest.mark.parametrize(("fc_hz", "sweep_low", "pilot_high"), [
    (250.0, 125.0, 62.5), (1600.0, 150.0, 640.0), (1800.0, 150.0, 720.0), (2000.0, 150.0, 800.0), (4000.0, 150.0, 800.0)])
def test_the_announced_capture_program_follows_the_corner_it_is_built_at(fc_hz, sweep_low, pilot_high):
    """So a pinned round must build its plan at the pinned corner."""
    program = build_verify_program(fc_hz, leading_pilot_gains_db=(-30.0, -20.0))
    pilots = [segment for segment in program.segments if segment.f2_hz is not None and segment.segment_id != "sweep_verify"]
    assert program.segment("sweep_verify").f1_hz == sweep_low
    assert len(pilots) == 2 and {segment.f2_hz for segment in pilots} == {pilot_high}
