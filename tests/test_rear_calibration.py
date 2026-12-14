# SPDX-FileCopyrightText: 2026 Jasper Curry
# SPDX-License-Identifier: Apache-2.0


import pytest

from jasper.active_speaker.rear_calibration import (
    MAX_ALLPASS_Q, RearCalibrationError, compile_rear_stage, read_rear_calibration,
)
from tests.active_speaker_fixtures import (
    rear_recipe_document, schema_one_rear_document,
)


def _compile(data):
    return compile_rear_stage(read_rear_calibration(data, sample_rate=48000),
                              front_channel=4, rear_channel=6, tweeter_channel=5, channel_count=8)


_ALLPASS = [{"freq": 100.0, "q": 0.7071}, {"freq": 338.0, "q": 0.7071}]


def test_stage_preserves_other_outputs_and_separates_rear_branch_timing():
    data = rear_recipe_document(direct_allpass=_ALLPASS)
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
    stage = _compile(rear_recipe_document(direct_allpass=sections))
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
    data = rear_recipe_document()
    entry = {"type": kind, "parameters": params}
    data["rear"]["cancellation"]["filters"] = [entry]
    assert _compile(data)["filters"]["rear_out6_cancellation_0"] == entry


def _with(path, value):
    def edit(document):
        *head, leaf = path
        for key in head:
            document = document[key]
        document[leaf] = value
    return edit


#: Documents the reader refuses by shape (ADR-0480). ``test_the_rear_contract_schema_and_the_reader_agree``
#: feeds these and :data:`ACCEPTED` to both doors.
REFUSED = {
    "schema_1": lambda d: d.clear() or d.update(schema_one_rear_document()),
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


@pytest.mark.parametrize("edit", [
    _with(("direct_allpass",), [{"freq": 24000.0, "q": 0.7}]),
    _with(("rear", "bass", "filters"), [{"type": "BiquadCombo", "parameters": {
        "type": "ButterworthLowpass", "freq": 24000.0, "order": 2}}]),
])
def test_the_reader_refuses_a_corner_at_nyquist(edit):
    """The one bound that hangs on the document's own rate, which the contract schema cannot state."""
    document = rear_recipe_document()
    edit(document)
    with pytest.raises(RearCalibrationError):
        read_rear_calibration(document, sample_rate=48000)
