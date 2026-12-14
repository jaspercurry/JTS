# SPDX-FileCopyrightText: 2026 Jasper Curry
# SPDX-License-Identifier: Apache-2.0

import math

import numpy as np
import pytest

from jasper.active_speaker.branch_chain import rear_stage_chain_response
from jasper.active_speaker.rear_calibration import (
    MAX_ALLPASS_Q, MAX_CHAIN_BOOST_DB, RearCalibrationError, compile_rear_stage, read_rear_calibration,
    rear_operating_facts,
)
from jasper.active_speaker.rear_seed import (
    LEVEL_GAP_NO_PAIR_ROW_IN_BAND, LEVEL_GAP_NO_PAIR_TAKE, REAR_SEED_BAND_EMPTY, REAR_SEED_GEOMETRY_UNDECLARED, rear_seed,
)
from jasper.audio_measurement.evidence_reasons import unavailable
from jasper.audio_measurement.measurement_geometry import DeclaredGeometry
from tests.active_speaker_fixtures import REAR_SEED_DRAFT, REAR_SEED_GEOMETRY, rear_seed_document


def _compile(data):
    return compile_rear_stage(read_rear_calibration(data, sample_rate=48000),
                              front_channel=4, rear_channel=6, tweeter_channel=5, channel_count=8)


_ALLPASS = [{"freq": 100.0, "q": 0.7071}, {"freq": 338.0, "q": 0.7071}]


def test_stage_preserves_other_outputs_and_separates_rear_branch_timing():
    data = rear_seed_document(direct_allpass=_ALLPASS)
    data["rear"]["cancellation"].update(gain_db=-0.84, delay_ms=1.14)
    data["rear"]["bass"].update(muted=True, delay_ms=0.5)
    stage = _compile(data)
    assert set(stage) == {"filters", "mixers", "pipeline"}
    filters = stage["filters"]
    assert filters["rear_out6_bass_delay"]["parameters"]["delay"] == 0.5
    assert filters["rear_out6_cancellation_delay"]["parameters"] == {"delay": 1.14, "unit": "ms"}
    assert filters["rear_out6_cancellation_gain"]["parameters"] == {"gain": -0.84, "inverted": True, "mute": False}
    assert filters["rear_out6_bass_gain"]["parameters"] == {"gain": 0, "inverted": False, "mute": True}
    assert not {0, 1, 2, 3, 7} & {channel for step in stage["pipeline"] for channel in step.get("channels", [])}
    split, summed = stage["mixers"]["rear_out6_split"], stage["mixers"]["rear_out6_sum"]
    assert split["channels"] == {"in": 8, "out": 9}
    assert summed["channels"] == {"in": 9, "out": 8}
    for row in summed["mapping"]:
        assert [source["channel"] for source in row["sources"]] == ([6, 8] if row["dest"] == 6 else [row["dest"]])
    assert read_rear_calibration(data) == data


@pytest.mark.parametrize("sections", [[], _ALLPASS[:1], _ALLPASS, [{"freq": 50.0, "q": MAX_ALLPASS_Q}] * 4])
def test_the_direct_path_is_the_same_all_pass_on_front_woofer_and_tweeter(sections):
    """Each direct step names the front woofer and the tweeter together, and every filter it names is an
    all-pass; an empty list leaves both channels untouched by the stage."""
    stage = _compile(rear_seed_document(direct_allpass=sections))
    direct = [step for step in stage["pipeline"] if step["type"] == "Filter" and {4, 5} & set(step["channels"])]
    if not sections:
        assert direct == []
        return
    assert [step["channels"] for step in direct] == [[4, 5]]
    assert [stage["filters"][name]["parameters"] for name in direct[0]["names"]] == [
        {"type": "Allpass", **section} for section in sections]


@pytest.mark.parametrize("kind,params", [
    ("Biquad", {"type": kind, "freq": 180, "q": 0.9, **({"gain": -3.0} if kind in {"Peaking", "Lowshelf", "Highshelf"} else {})})
    for kind in ("Highpass", "Lowpass", "Peaking", "Lowshelf", "Highshelf", "Allpass")
] + [("Biquad", {"type": kind, "freq": 180, "q": 0.9, "gain": 6.0})
     for kind in ("Peaking", "Lowshelf", "Highshelf")
] + [("BiquadCombo", {"type": kind, "freq": 200, "order": 4})
     for kind in ("ButterworthHighpass", "ButterworthLowpass", "LinkwitzRileyHighpass", "LinkwitzRileyLowpass")])
def test_filters_keep_all_parameters(kind, params):
    data = rear_seed_document()
    entry = {"type": kind, "parameters": params}
    data["rear"]["cancellation"]["filters"] = [entry]
    assert _compile(data)["filters"]["rear_out6_cancellation_0"] == entry


def _schema_one():
    """A schema-1 document as a tune applied before ADR-0480 stored it."""
    document = rear_seed_document()
    del document["direct_allpass"], document["basis"]
    return {**document, "schema": 1, "case": "electrical_dsp", "phase_convention": "positive_delay_has_negative_phase",
            "common_delay_ms": 0.0, "front": {**document["rear"]["bass"], "filters": []},
            "boundary": {"front": [], "rear": []}, "included_stages": {"front": [], "rear": []},
            "rear": {"mode": "branches", **document["rear"]}}


def _with(path, value):
    def edit(document):
        *head, leaf = path
        for key in head:
            document = document[key]
        document[leaf] = value
    return edit


#: Documents the reader refuses by shape (ADR-0480); the contract schema refuses the same set.
REFUSED = {
    "schema_1": lambda d: d.clear() or d.update(_schema_one()),
    "schema_3": _with(("schema",), 3),
    **{f"removed_{key}": _with((key,), value) for key, value in (
        ("common_delay_ms", 0.0), ("front", {}), ("boundary", {"front": [], "rear": []}), ("case", "electrical_dsp"),
        ("phase_convention", "positive_delay_has_negative_phase"), ("geometry", {}), ("included_stages", {}),
        ("conditions", {}), ("valid_band_hz", None), ("assumptions", []), ("reference", {}), ("targets", {}))},
    "rear_mode": _with(("rear", "mode"), "branches"),
    "allpass_extra_key": _with(("direct_allpass",), [{"freq": 100.0, "q": 0.7, "gain": 0.0}]),
    "allpass_missing_q": _with(("direct_allpass",), [{"freq": 100.0}]),
    "five_sections": _with(("direct_allpass",), [{"freq": 100.0, "q": 0.7}] * 5),
    "allpass_q_over": _with(("direct_allpass",), [{"freq": 100.0, "q": MAX_ALLPASS_Q + 0.01}]),
    "allpass_q_zero": _with(("direct_allpass",), [{"freq": 100.0, "q": 0.0}]),
    "allpass_at_nyquist": _with(("direct_allpass",), [{"freq": 24000.0, "q": 0.7}]),
    "negative_branch_delay": _with(("rear", "cancellation", "delay_ms"), -0.01),
    "basis_not_object": _with(("basis",), []),
    "branch_gain_boost": _with(("rear", "bass", "gain_db"), 0.1),
    "branch_gain_below_floor": _with(("rear", "bass", "gain_db"), -151),
    "branch_gain_text": _with(("rear", "bass", "gain_db"), "0"),
    "branch_gain_nan": _with(("rear", "bass", "gain_db"), float("nan")),
    "branch_delay_bool": _with(("rear", "bass", "delay_ms"), True),
    "branch_inverted_int": _with(("rear", "bass", "inverted"), 1),
    "allpass_filter_q_over": _with(("rear", "cancellation", "filters"),
                                   [{"type": "Biquad", "parameters": {"type": "Allpass", "freq": 200, "q": MAX_ALLPASS_Q + 1}}]),
    **{f"{kind}_gain_over": _with(("rear", "cancellation", "filters"),
                                  [{"type": "Biquad", "parameters": {"type": kind, "freq": 200, "q": 0.9, "gain": 6.01}}])
       for kind in ("Peaking", "Lowshelf", "Highshelf")},
}

#: Documents both doors accept.
ACCEPTED = {
    "seed": lambda d: None,
    "four_sections": _with(("direct_allpass",), [{"freq": 100.0, "q": MAX_ALLPASS_Q}] * 4),
    "basis_free": _with(("basis",), {"round_id": "r1", "inputs": {"spacing_m": 0.33}}),
    "allpass_filter_at_cap": _with(("rear", "cancellation", "filters"),
                                   [{"type": "Biquad", "parameters": {"type": "Allpass", "freq": 200, "q": MAX_ALLPASS_Q}}]),
}


def edited(edit):
    document = rear_seed_document()
    edit(document)
    return document


@pytest.mark.parametrize("name", sorted(REFUSED))
def test_the_reader_refuses_by_shape(name):
    with pytest.raises(RearCalibrationError):
        read_rear_calibration(edited(REFUSED[name]), sample_rate=48000)


@pytest.mark.parametrize("name", sorted(ACCEPTED))
def test_the_reader_accepts(name):
    document = edited(ACCEPTED[name])
    assert read_rear_calibration(document, sample_rate=48000) == document


def _geometry(back_m: float | None = 0.2, depth_m: float | None = 0.3, toe_deg: float | None = 0.0) -> DeclaredGeometry:
    return DeclaredGeometry(speaker_height_m=0.84, mic_height_m=0.84, distance_m=1.0,
                            cabinet_back_wall_m=back_m, cabinet_depth_m=depth_m, toe_in_degrees=toe_deg)


@pytest.mark.parametrize("spacing_mm, back_m, depth_m, toe_deg, band_hz, net_delay_ms", [
    # jts3: woofers 0.33 m apart, the front panel 0.5 m from the wall.
    pytest.param(330.0, 0.2, 0.3, 0.0, (114.33, 259.85), 0.5773, id="jts3"),
    pytest.param(250.0, 0.4, 0.3, 60.0, (103.94, 343.0), 0.4373, id="toed_in"),
])
def test_the_seed_takes_its_corners_and_its_delay_from_the_declared_geometry(spacing_mm, back_m, depth_m, toe_deg,
                                                                              band_hz, net_delay_ms):
    """The cancellation band runs from c/(6 x the front panel's wall distance) to c/(4 x the woofer spacing);
    that branch is inverted and its delay plus its low-pass make 0.6 x spacing / c at the band centre, or the
    low-pass alone where that is longer, since the direct path carries no delay (ADR-0480); the bass
    branch hands over in phase at the band's foot. The seed passes the validator and plays audible."""
    draft = {"manual_settings": {"rear_woofer_spacing_mm": spacing_mm}}
    seed = read_rear_calibration(rear_seed(48000, draft=draft, geometry=_geometry(back_m, depth_m, toe_deg), views=()),
                                 sample_rate=48000)
    facts = rear_operating_facts(seed)
    assert facts["band_hz"] == pytest.approx(band_hz, abs=0.01)
    assert facts["bass_lowpass_hz"] == pytest.approx(band_hz[0], abs=0.01)
    bass, cancellation = seed["rear"]["bass"], seed["rear"]["cancellation"]
    assert (seed["rear_muted"], bass["inverted"], bass["delay_ms"], cancellation["inverted"]) == (False, False, 0, True)
    centre = math.sqrt(band_hz[0] * band_hz[1])
    grid = np.array([centre / 1.001, centre, centre * 1.001])
    lowpass = {**cancellation, "inverted": False,
               "filters": [item for item in cancellation["filters"] if item["parameters"]["type"].endswith("Lowpass")]}

    def net_ms(chain):
        phase = np.unwrap(np.angle(rear_stage_chain_response(chain, grid)))
        return -(phase[2] - phase[0]) / (2 * np.pi * (grid[2] - grid[0])) * 1e3

    assert net_ms(lowpass) == pytest.approx(max(net_delay_ms, net_ms({**lowpass, "delay_ms": 0.0})), abs=0.001)
    assert seed["direct_allpass"] == []


def _band(centre_hz: float, gap_db: float) -> dict:
    return {"band_hz": [centre_hz / 2 ** (1 / 6), centre_hz * 2 ** (1 / 6)], "front_db": -30.0, "rear_db": -30.0 + gap_db}


def _pair_views(gap_db: float) -> list[dict]:
    """A pair view whose mark reads ``gap_db`` at 125, 160 and 200 Hz and 9 dB at 63 Hz, and whose
    pose behind the cabinet reads -12 dB at 160 Hz."""
    return [{"pair": {"positions": {
        "az+0.00_el+0.00_d+1.00": {"bands": [_band(hz, gap_db) for hz in (125.0, 160.0, 200.0)] + [_band(63.0, 9.0)]},
        "behind_az+0.00_el+0.00_d+0.10": {"bands": [_band(160.0, -12.0)]},
    }}}]


@pytest.mark.parametrize("gap_db, trim_db", [(2.5, -2.5), (-3.0, 3.0), (-9.0, MAX_CHAIN_BOOST_DB)])
def test_the_seed_levels_the_rear_woofer_by_the_pair_takes_gap_at_the_mark(gap_db, trim_db):
    """One flat trim on both rear branches, read from the mark's third octaves inside the band;
    a band below it and the pose behind the cabinet are not read."""
    seed = rear_seed(48000, draft=REAR_SEED_DRAFT, geometry=REAR_SEED_GEOMETRY, views=_pair_views(gap_db))
    assert [item["parameters"]["gain"] for branch in ("bass", "cancellation")
            for item in seed["rear"][branch]["filters"] if item["parameters"]["type"] == "Lowshelf"] == [trim_db] * 2
    assert seed["basis"] == {"trim_db": trim_db, "level_gap_db": gap_db, "level_gap_reason": ""}
    assert read_rear_calibration(seed, sample_rate=48000)


@pytest.mark.parametrize("geometry, views, reason", [
    # A summed rear view carries no pair section.
    pytest.param(REAR_SEED_GEOMETRY, [{"candidates": []}], LEVEL_GAP_NO_PAIR_TAKE, id="no_pair_take"),
    # The front panel 0.25 m from the wall: the band, 228.7-259.8 Hz, holds no third-octave centre.
    pytest.param(_geometry(back_m=0.05, depth_m=0.2), _pair_views(2.5), LEVEL_GAP_NO_PAIR_ROW_IN_BAND,
                 id="no_pair_row_in_band"),
])
def test_a_seed_that_reads_no_level_gap_says_why(geometry, views, reason):
    """The seed still ships, at a 0 dB trim, with the reason its level gap is null."""
    seed = rear_seed(48000, draft=REAR_SEED_DRAFT, geometry=geometry, views=views)
    assert seed["basis"] == {"trim_db": 0.0, "level_gap_db": None, "level_gap_reason": reason}
    assert read_rear_calibration(seed, sample_rate=48000)


@pytest.mark.parametrize("draft, geometry, missing", [
    ({}, REAR_SEED_GEOMETRY, ["rear_woofer_spacing_mm"]),
    (REAR_SEED_DRAFT, None, ["cabinet_back_wall_m", "cabinet_depth_m", "toe_in_degrees"]),
    (REAR_SEED_DRAFT, _geometry(depth_m=None, toe_deg=None), ["cabinet_depth_m", "toe_in_degrees"]),
])
def test_the_seed_names_each_missing_declaration_instead_of_a_default(draft, geometry, missing):
    assert rear_seed(48000, draft=draft, geometry=geometry, views=()) == unavailable(
        REAR_SEED_GEOMETRY_UNDECLARED, {"missing": missing})


@pytest.mark.parametrize("spacing_mm, back_m, corners_hz", [
    # Woofers 0.33 m apart, the front panel 0.2 m from the wall: nearer than 2d/3 = 0.22 m.
    pytest.param(330.0, 0.05, (285.8333, 259.8485), id="nearer"),
    # Woofers 0.3 m apart, the front panel at 2d/3 = 0.2 m: both corners are 285.8333 Hz.
    pytest.param(300.0, 0.05, (285.8333, 285.8333), id="at_the_edge"),
    pytest.param(300.0, 0.0501, None, id="just_farther"),
])
def test_a_panel_at_or_nearer_the_wall_than_two_thirds_of_the_spacing_has_no_seed(spacing_mm, back_m, corners_hz):
    """The hand-over high-pass at or above the low-pass leaves the pair no band to cancel; a front
    panel 0.1 mm farther out than the edge gets a seed."""
    draft = {"manual_settings": {"rear_woofer_spacing_mm": spacing_mm}}
    seed = rear_seed(48000, draft=draft, geometry=_geometry(back_m=back_m, depth_m=0.15), views=())
    if corners_hz is None:
        assert rear_operating_facts(read_rear_calibration(seed, sample_rate=48000))["band_hz"] == [285.6905, 285.8333]
        return
    assert seed == unavailable(REAR_SEED_BAND_EMPTY, {
        "handover_hz": corners_hz[0], "lowpass_hz": corners_hz[1], "front_panel_to_wall_m": 0.2,
        "rear_woofer_spacing_m": spacing_mm / 1000})
