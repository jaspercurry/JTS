# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""One table for the five prescription doors: what each refuses, by code and evidence."""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping
from typing import Any

import pytest

from jasper.active_speaker.crossover import (
    alignment_prescription as alignment, blend_prescription as blend,
    topology_prescription as topology,
)
from jasper.active_speaker.drivers import prescription as driver
from jasper.active_speaker.room import prescription as room
from jasper.active_speaker.tune.section_rules import (
    SECTION_PRESCRIPTION_MAX_BYTES, BlendPrescriptionRefused, check_section_size,
)
from jasper.platform.biquad import EVALUABLE_HZ_MAX, EVALUABLE_HZ_MIN, EVALUABLE_Q_MAX, EVALUABLE_Q_MIN, SHELF_Q
from tests.active_speaker.room.test_crossover_v2_room_prescription import MEDIAN_SHA256, _room_median

_PEAK = {"biquad_type": "Peaking", "freq": 2000.0, "q": 2.0, "gain": -1.5}
_SHELF = {"role": "woofer", "biquad_type": "Lowshelf", "freq": 100.0, "q": "ignored", "gain": -2.0}
_BANDS = {"woofer": (40.0, 1600.0), "tweeter": (1600.0, 20000.0)}


def _read_room(raw: Any) -> Any:
    return room.read_room_prescription(
        raw, room_median=room.read_room_median(_room_median()), room_median_sha256=MEDIAN_SHA256,
        round_id="round-7", sides=("mono",))


#: Door -> its reader on one fixed speaker, a document it accepts, and its closed vocabulary.
DOORS: dict[str, tuple[Callable[[Any], Any], dict[str, Any], frozenset[str]]] = {
    "driver": (lambda raw: driver.read_driver_prescription(
        raw, packet_fingerprint="fp", passbands_hz=_BANDS, incumbent_filters=None,
        speaker_roles=("woofer", "tweeter"), protection_floors_hz={"tweeter": 1600.0}),
        {"kind": driver.DRIVER_PRESCRIPTION_KIND, "filters": [{"role": "tweeter", **_PEAK}]},
        driver.DRIVER_PRESCRIPTION_REFUSAL_REASONS),
    "blend": (lambda raw: blend.read_blend_prescription(
        raw, packet_fingerprint="fp", band_hz=(800.0, 3200.0), fc_hz=1600.0),
        {"kind": blend.PRESCRIPTION_KIND, "filters": [_PEAK]}, blend.BLEND_PRESCRIPTION_REFUSAL_REASONS),
    "room": (_read_room, {"kind": room.ROOM_PRESCRIPTION_KIND, "sides": {"mono": [_PEAK]}},
             room.ROOM_PRESCRIPTION_REFUSAL_REASONS),
    "alignment": (lambda raw: alignment.read_alignment_prescription(raw, fc_hz=1600.0, declared_bounds_us=None),
                  {"kind": alignment.ALIGNMENT_PRESCRIPTION_KIND, "delay_us": -300.0},
                  alignment.ALIGNMENT_PRESCRIPTION_REFUSAL_REASONS),
    "topology": (lambda raw: topology.read_topology_prescription(
        raw, declared_floor_hz=1600.0, lower_driver_ceiling_hz=4000.0, upper_driver_band_low_hz=None,
        minimum_slope_db_per_octave=None, beaming_ceiling_hz=None),
        {"kind": topology.TOPOLOGY_PRESCRIPTION_KIND, "fc_hz": 2400.0, "order": 4},
        topology.TOPOLOGY_PRESCRIPTION_REFUSAL_REASONS),
}
#: Door -> its malformed, unsupported-version and prohibited-key codes.
HEADER_CODES = {
    "driver": ("driver_prescription_malformed", "driver_prescription_schema_unsupported",
               "driver_prescription_prohibited_field"),
    "blend": ("prescription_malformed", "prescription_schema_unsupported", "prescription_prohibited_field"),
    "room": ("prescription_malformed", "prescription_schema_unsupported", "prescription_prohibited_field"),
    "alignment": ("prescription_malformed", "alignment_prescription_schema_unsupported", "prescription_malformed"),
    "topology": ("topology_malformed", "topology_prescription_schema_unsupported", "topology_malformed"),
}
#: A field name each door does not take, retired ones included.
_ALIEN = {"driver": "expected_delta_db", "blend": "positional_support", "room": "pinned_trim_db",
          "alignment": "basis_artifact", "topology": "checked_against_search_band_hz"}
_ABSENT = object()


def _header_rows() -> list[Any]:
    rows: list[tuple[str, str, Any, str, dict[str, Any]]] = []
    for door, (malformed, unsupported, prohibited) in HEADER_CODES.items():
        filters = door in {"driver", "blend", "room"}
        supported = {"supported": 1} if filters else {}
        alien = _ALIEN[door]
        rows += [
            (door, "not_a_mapping", ["kind"], malformed, {}),
            (door, "text", "kind", malformed, {}),
            (door, "unknown_field", {alien: 1}, malformed, {"unknown": [alien]} if door == "blend" else {}),
            (door, "unknown_field_before_kind", {alien: 1, "kind": "nope"}, malformed,
             {"unknown": [alien]} if door == "blend" else {}),
            (door, "other_kind", {"kind": "nope"}, malformed, {}),
            (door, "no_kind", {"kind": _ABSENT}, malformed, {}),
            (door, "kind_before_version", {"kind": None, "artifact_schema_version": 2}, malformed, {}),
            (door, "other_version", {"artifact_schema_version": 2}, unsupported, supported),
            (door, "no_version", {"artifact_schema_version": _ABSENT}, unsupported, supported),
            (door, "prohibited_keys_before_unknown_field",
             {"volume_db": -3, "role_attenuations_db": {"tweeter": -2.0}, alien: 1}, prohibited,
             {"prohibited": ["role_attenuations_db", "volume_db"]} if filters else {}),
            (door, "nested_prohibited_key", {"prescriber": {"shell": "x"}}, prohibited,
             {"prohibited": ["shell"]} if filters else {}),
            (door, "rationale_not_text", {"rationale": 7}, malformed, {}),
        ]
    return [pytest.param(door, change, code, evidence, id=f"{door}-{name}")
            for door, name, change, code, evidence in rows]


def _filter_rows() -> list[Any]:
    rows: list[Any] = []
    hz, qs = [EVALUABLE_HZ_MIN, EVALUABLE_HZ_MAX], [EVALUABLE_Q_MIN, EVALUABLE_Q_MAX]
    for door, malformed in (("driver", "driver_filter_malformed"), ("blend", "filter_malformed"),
                            ("room", "filter_malformed")):
        _, document, _ = DOORS[door]
        peak = (document["filters"] if "filters" in document else document["sides"]["mono"])[0]
        role = {"role": "tweeter"} if door == "driver" else {}
        for name, change, evidence in (
            ("junk", "junk", {}), ("extra_field", {"extra": 1}, {}), ("no_q", {"q": _ABSENT}, {}),
            ("q_text", {"q": "2"}, {}), ("gain_bool", {"gain": True}, {}), ("freq_nan", {"freq": math.nan}, {}),
            ("freq_past_float", {"freq": 10**400}, {}), ("freq_zero", {"freq": 0.0}, {}),
            ("type_the_emitter_lacks", {"biquad_type": "Notch"}, {}), ("null_type", {"biquad_type": None}, {}),
            ("type_that_does_not_hash", {"biquad_type": ["Peaking"]}, {}),
            ("freq_below_evaluable", {"freq": 0.5}, {**role, "freq_hz": 0.5, "evaluable_hz": hz}),
            ("freq_past_evaluable", {"freq": 23999.0}, {**role, "freq_hz": 23999.0, "evaluable_hz": hz}),
            ("freq_before_q", {"freq": 23999.0, "q": 0.0}, {**role, "freq_hz": 23999.0, "evaluable_hz": hz}),
            ("q_below_evaluable", {"q": 5e-5}, {"q": 5e-5, "evaluable_q": qs}),
            ("q_past_evaluable", {"q": 2e6}, {"q": 2e6, "evaluable_q": qs}),
            ("gain_underflows", {"gain": -13000.0}, {}),
        ):
            rows.append(pytest.param(door, _with_filter(document, _merged(peak, change)), malformed, evidence,
                                     id=f"{door}-{name}"))
        # A blend boost is refused as one whatever else is wrong with it.
        for name, change in (("gain_overflows", {"gain": 20000.0}), ("boost_past_evaluable", {"gain": 3.0, "freq": 0.5})):
            over = {"field": "filters[0].gain", "value": change["gain"], "limit": 0.0, "unit": "dB"}
            rows.append(pytest.param(
                door, _with_filter(document, _merged(peak, change)),
                "boost_route_unavailable" if door == "blend" else malformed,
                over if door == "blend" else {} if name == "gain_overflows" else
                {**role, "freq_hz": 0.5, "evaluable_hz": hz}, id=f"{door}-{name}"))
    return rows


def _merged(base: Mapping[str, Any], change: Any) -> Any:
    if not isinstance(change, Mapping):
        return change
    return {key: value for key, value in {**base, **change}.items() if value is not _ABSENT}


def _with_filter(document: Mapping[str, Any], entry: Any) -> dict[str, Any]:
    return {"filters": [entry]} if "filters" in document else {"sides": {"mono": [entry]}}


_FIELD_ROWS = [
    ("driver", {"filters": None}, "driver_filter_malformed"),
    ("driver", {"filters": {"0": _PEAK}}, "driver_filter_malformed"),
    ("driver", {"filters": [_PEAK]}, "driver_filter_malformed"),
    ("driver", {"filters": [{**_PEAK, "role": " "}]}, "driver_filter_malformed"),
    ("driver", {"filters": [{**_PEAK, "role": "mid"}]}, "driver_role_unknown"),
    ("driver", {"filters": [{**_SHELF, "gain": math.inf}]}, "driver_filter_malformed"),
    ("driver", {"filters": [{**_PEAK, "role": "woofer", "freq": 900.0}, _SHELF]}, "driver_filter_malformed"),
    # The filters are read before the rationale, and the rationale before the pins.
    ("driver", {"filters": None, "rationale": 7}, "driver_filter_malformed"),
    ("driver", {"pinned_trim_db": 7, "rationale": 7}, "driver_prescription_malformed"),
    ("driver", {"pinned_trim_db": 7}, "driver_trim_pin_malformed"),
    ("blend", {"filters": None}, "filter_malformed"),
    ("blend", {"filters": "Peaking"}, "filter_malformed"),
    ("blend", {"filters": [_PEAK, _PEAK, "junk"]}, "filter_malformed"),
    ("blend", {"filters": [{**_PEAK, "role": "woofer"}]}, "filter_malformed"),
    ("blend", {"filters": [{"freq": 2000.0, "q": 2.0, "gain": -1.5}]}, "filter_malformed"),
    ("blend", {"filters": [{**_PEAK, "biquad_type": "Lowshelf"}]}, "filter_malformed"),
    ("blend", {"filters": None, "rationale": 7}, "prescription_malformed"),
    ("room", {"sides": None}, "side_malformed"),
    ("room", {"sides": {"mono": {"0": _PEAK}}}, "side_malformed"),
    ("room", {"sides": {"mono": "Peaking"}}, "side_malformed"),
    ("room", {"sides": {"left": [_PEAK]}}, "side_malformed"),
    ("room", {"sides": {"mono": [_PEAK], " mono ": [_PEAK]}}, "side_malformed"),
    ("room", {"sides": None, "rationale": 7}, "prescription_malformed"),
    *(("alignment", {"delay_us": value}, "prescription_delay_invalid")
      for value in (_ABSENT, None, "-450", True, math.nan, -math.inf, 10**400, -20_000.1)),
    # The measurement frame's words, the third polarity action, and values that do not hash.
    *(("alignment", {"polarity": value}, "prescription_polarity_invalid")
      for value in ("inverted", "normal", "review", "KEEP", "", -1, True, ["keep"], {"polarity": "keep"})),
    *(("topology", {"fc_hz": value}, "topology_fc_invalid")
      for value in (_ABSENT, "2400", True, math.nan, math.inf, 0.0, -2400.0)),
    *(("topology", {"order": value}, "topology_order_invalid") for value in (_ABSENT, None, "4", 4.0, 4.7, True)),
    *(("topology", {"order": value}, "topology_order_unsupported") for value in (1, 6, 16)),
    # Polarity is the alignment door's field.
    ("topology", {"polarity": "invert"}, "topology_malformed"),
]


@pytest.mark.parametrize("door,change,code,evidence", [
    *_header_rows(), *_filter_rows(),
    *(pytest.param(door, change, code, None, id=f"{door}-field{index}")
      for index, (door, change, code) in enumerate(_FIELD_ROWS)),
])
def test_a_door_refuses_this_input_with_this_code(door, change, code, evidence):
    read, document, reasons = DOORS[door]
    valid = {"artifact_schema_version": 1, **document}
    assert read(valid) is not None

    with pytest.raises(BlendPrescriptionRefused) as refused:
        read(_merged(valid, change))

    assert refused.value.reason == code
    assert code in reasons
    if evidence is not None:
        assert refused.value.evidence == evidence


@pytest.mark.parametrize("door,filters,expected", [
    *((door, [], []) for door in ("driver", "blend", "room")),
    ("driver", [{**_PEAK, "role": " tweeter ", "freq": 5000, "q": 5, "gain": 3}, _SHELF],
     [{"role": "tweeter", **_PEAK, "freq": 5000.0, "q": 5.0, "gain": 3.0}, {**_SHELF, "q": SHELF_Q}]),
    ("driver", [{key: value for key, value in _SHELF.items() if key != "q"}], [{**_SHELF, "q": SHELF_Q}]),
    ("blend", [_PEAK, {**_PEAK, "freq": 1500, "q": 4, "gain": 0}], [_PEAK, {**_PEAK, "freq": 1500.0, "q": 4.0, "gain": 0.0}]),
    ("room", [{**_PEAK, "freq": 33, "q": 3, "gain": -2}, {"freq": 60.0, "q": 2.0, "gain": -2.0}],
     [{"freq": 33.0, "q": 3.0, "gain": -2.0}, {"freq": 60.0, "q": 2.0, "gain": -2.0}]),
])
def test_an_accepted_filter_list_is_reduced_to_the_emitters_record(door, filters, expected):
    read, document, _ = DOORS[door]
    key = "filters" if "filters" in document else "sides"
    accepted = read({"artifact_schema_version": 1, **document, key: filters if key == "filters" else {"mono": filters}})
    records = accepted.filters if key == "filters" else accepted.sides["mono"]
    assert [list(record.items()) for record in records] == [list(record.items()) for record in expected]


def test_a_section_is_refused_one_byte_past_its_cap():
    at_cap = {"rationale": "x" * (SECTION_PRESCRIPTION_MAX_BYTES - len('{"rationale": ""}'))}
    check_section_size(at_cap, reason="too_large")
    with pytest.raises(BlendPrescriptionRefused) as refused:
        check_section_size({"rationale": at_cap["rationale"] + "x"}, reason="too_large")
    assert (refused.value.reason, refused.value.evidence) == ("too_large", {
        "max_bytes": SECTION_PRESCRIPTION_MAX_BYTES, "got_bytes": SECTION_PRESCRIPTION_MAX_BYTES + 1})
