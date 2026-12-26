# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from dataclasses import replace

import yaml

from jasper.active_speaker.graph import predicates as gs
from jasper.active_speaker.declaration.preset import SUPPORTED_LR_ORDERS

MUTE_GAIN = -120.0

# out0 is hard-muted and wired. out1 is an unmuted tweeter behind its protective high-pass
# and limiter.
EMITTED = """\
filters:
  as_out0_commission_mute:
    type: Gain
    parameters: { gain: -120.0, mute: true, inverted: false }
  as_out1_commission_mute:
    type: Gain
    parameters: { gain: 0.0, mute: false, inverted: false }
  as_tweeter_protective_hp:
    type: BiquadCombo
    parameters: { type: LinkwitzRileyHighpass, freq: 1600.0, order: 4 }
  as_tweeter_startup_limiter:
    type: Limiter
    parameters: { clip_limit: -12.0, soft_clip: true }
pipeline:
  - type: Filter
    channels: [0]
    names: [as_out0_commission_mute]
  - type: Filter
    channels: [1]
    names: [as_tweeter_protective_hp, as_tweeter_startup_limiter, as_out1_commission_mute]
"""


def _dict_graph(*, channel_sugar: bool = False) -> dict:
    """The same graph as a dict; ``channel_sugar`` uses CamillaDSP's scalar ``channel: N``."""
    tw_step = {
        "type": "Filter",
        "names": [
            "as_tweeter_protective_hp",
            "as_tweeter_startup_limiter",
            "as_out1_commission_mute",
        ],
    }
    out0_step = {"type": "Filter", "names": ["as_out0_commission_mute"]}
    if channel_sugar:
        tw_step["channel"] = 1
        out0_step["channel"] = 0
    else:
        tw_step["channels"] = [1]
        out0_step["channels"] = [0]
    return {
        "filters": {
            "as_out0_commission_mute": {
                "type": "Gain",
                "parameters": {"gain": -120.0, "mute": True},
            },
            "as_out1_commission_mute": {
                "type": "Gain",
                "parameters": {"gain": 0.0, "mute": False},
            },
            "as_tweeter_protective_hp": {
                "type": "BiquadCombo",
                "parameters": {
                    "type": "LinkwitzRileyHighpass",
                    "freq": 1600.0,
                    "order": 4,
                },
            },
            "as_tweeter_startup_limiter": {
                "type": "Limiter",
                "parameters": {"clip_limit": -12.0, "soft_clip": True},
            },
        },
        "pipeline": [out0_step, tw_step],
    }


def test_float_matches():
    assert gs.float_matches(-120.0, MUTE_GAIN)
    assert gs.float_matches("-120.0", MUTE_GAIN)
    assert not gs.float_matches(-119.0, MUTE_GAIN)
    assert not gs.float_matches(None, MUTE_GAIN)
    assert not gs.float_matches("nope", MUTE_GAIN)
    assert not gs.float_matches(10**400, MUTE_GAIN)


def test_adapters_agree_on_the_same_graph():
    views = [
        gs.view_from_yaml_dict(yaml.safe_load(EMITTED)),
        gs.view_from_camilla_dict(_dict_graph()),
        gs.view_from_camilla_dict(_dict_graph(channel_sugar=True)),
    ]
    for view in views:
        assert view.parsed_ok
        assert gs.output_hard_muted_and_wired(
            view, 0, mute_name="as_out0_commission_mute", mute_gain_db=MUTE_GAIN
        )
        assert gs.pipeline_contains_chain(
            view,
            channels={1},
            required_names=(
                "as_tweeter_protective_hp",
                "as_tweeter_startup_limiter",
            ),
        )


def test_camilla_dict_adapter_fails_closed_on_non_dict():
    view = gs.view_from_camilla_dict(None)
    assert not view.parsed_ok
    assert not gs.output_hard_muted_and_wired(
        view, 0, mute_name="as_out0_commission_mute", mute_gain_db=MUTE_GAIN
    )


def test_camilla_dict_channel_sugar_and_list_equivalent():
    sugar = gs.view_from_camilla_dict(_dict_graph(channel_sugar=True))
    listed = gs.view_from_camilla_dict(_dict_graph(channel_sugar=False))
    assert gs.pipeline_contains_chain(
        sugar, channels={0}, required_names=("as_out0_commission_mute",)
    )
    assert gs.pipeline_contains_chain(
        listed, channels={0}, required_names=("as_out0_commission_mute",)
    )
    weird = gs.view_from_camilla_dict(
        {"pipeline": [{"type": "Filter", "channel": True, "names": ["x"]}]}
    )
    assert not gs.pipeline_contains_chain(weird, channels={1}, required_names=("x",))


def test_filter_param_matches():
    view = gs.view_from_yaml_dict(yaml.safe_load(EMITTED))
    assert gs.filter_param_matches(
        view, "as_out0_commission_mute", filter_type="Gain",
        params={"gain": MUTE_GAIN, "mute": True},
    )
    assert not gs.filter_param_matches(
        view, "as_out0_commission_mute", filter_type="Limiter", params={}
    )
    assert not gs.filter_param_matches(
        view, "as_out0_commission_mute", filter_type="Gain", params={"gain": 0.0}
    )
    assert not gs.filter_param_matches(
        view, "as_out0_commission_mute", filter_type="Gain", params={"mute": False}
    )
    assert not gs.filter_param_matches(
        view, "does_not_exist", filter_type="Gain", params={}
    )


def test_pipeline_contains_chain_requires_exact_channels():
    view = gs.view_from_yaml_dict(yaml.safe_load(EMITTED))
    assert gs.pipeline_contains_chain(
        view, channels={1},
        required_names=("as_tweeter_protective_hp", "as_tweeter_startup_limiter"),
    )
    assert not gs.pipeline_contains_chain(
        view, channels={0}, required_names=("as_tweeter_protective_hp",)
    )
    assert not gs.pipeline_contains_chain(
        view, channels={0, 1}, required_names=("as_tweeter_protective_hp",)
    )


def _tweeter_hp_view(order: int):
    return gs.view_from_camilla_dict(
        {
            "filters": {
                "tweeter_hp": {
                    "type": "BiquadCombo",
                    "parameters": {
                        "type": "LinkwitzRileyHighpass",
                        "freq": 1_600.0,
                        "order": order,
                    },
                }
            },
            "pipeline": [
                {"type": "Filter", "channels": [1], "names": ["tweeter_hp"]}
            ],
        }
    )


def _tweeter_guard_view(order: int):
    return gs.view_from_camilla_dict(
        {
            "filters": {
                "tweeter_hp": {
                    "type": "BiquadCombo",
                    "parameters": {
                        "type": "LinkwitzRileyHighpass",
                        "freq": 1_600.0,
                        "order": order,
                    },
                },
                "tweeter_limiter": {
                    "type": "Limiter",
                    "parameters": {"clip_limit": -6.0, "soft_clip": True},
                },
            },
            "pipeline": [
                {
                    "type": "Filter",
                    "channels": [1],
                    "names": ["tweeter_hp", "tweeter_limiter"],
                }
            ],
        }
    )


def test_the_emitted_graph_is_still_proved_against_the_derived_slope():
    """See #2897."""
    requirement = {
        "kind": "highpass",
        "cutoff_hz": 1_600.0,
        "minimum_slope_db_per_octave": 24.0,
        "family_or_equivalent": "equivalent_or_steeper",
    }
    for order in (4, 8):
        assert gs.protection_requirement_present(
            _tweeter_hp_view(order),
            output_index=1,
            allowed_channels={1},
            requirement=requirement,
        )
    assert not gs.protection_requirement_present(
        _tweeter_hp_view(2),
        output_index=1,
        allowed_channels={1},
        requirement=requirement,
    )


def test_the_l0_emit_gates_enforce_no_slope_above_12_db_per_octave():
    """These gates accept every order that the emitter can write. The topology prescription and
    ``protection_requirement_present`` apply the slope bounds."""
    for order in sorted(SUPPORTED_LR_ORDERS):
        assert gs.output_highpass_protected(
            _tweeter_hp_view(order),
            channel=1,
            allowed_channels={1},
            min_corner_hz=400.0,
        )
        assert gs.tweeter_guard_present(
            _tweeter_guard_view(order),
            channels={1},
            hp_name="tweeter_hp",
            limiter_name="tweeter_limiter",
            limiter_clip_ceiling_db=-3.0,
        )
    # What it does refuse is below every order that the emitter can write.
    assert not gs.tweeter_guard_present(
        _tweeter_guard_view(1),
        channels={1},
        hp_name="tweeter_hp",
        limiter_name="tweeter_limiter",
        limiter_clip_ceiling_db=-3.0,
    )


def test_protection_requirement_allows_only_same_role_grouped_channels():
    requirement = {
        "kind": "highpass",
        "cutoff_hz": 1_200.0,
        "minimum_slope_db_per_octave": 24.0,
        "family_or_equivalent": "equivalent_or_steeper",
    }
    grouped = gs.view_from_camilla_dict(
        {
            "filters": {
                "stereo_tweeter_hp": {
                    "type": "BiquadCombo",
                    "parameters": {
                        "type": "LinkwitzRileyHighpass",
                        "freq": 1_600.0,
                        "order": 4,
                    },
                }
            },
            "pipeline": [
                {
                    "type": "Filter",
                    "channels": [1, 3],
                    "names": ["stereo_tweeter_hp"],
                }
            ],
        }
    )

    assert gs.protection_requirement_present(
        grouped,
        output_index=1,
        allowed_channels={1, 3},
        requirement=requirement,
    )
    assert gs.protection_requirement_present(
        grouped,
        output_index=3,
        allowed_channels={1, 3},
        requirement=requirement,
    )
    assert not gs.protection_requirement_present(
        grouped,
        output_index=1,
        allowed_channels={1},
        requirement=requirement,
    )

    cross_role = replace(
        grouped,
        pipeline_steps=(
            replace(grouped.pipeline_steps[0], channels=frozenset({0, 1})),
        ),
    )
    assert not gs.protection_requirement_present(
        cross_role,
        output_index=1,
        allowed_channels={1, 3},
        requirement=requirement,
    )


def test_hard_mute_requires_both_gain_and_wiring():
    view = gs.view_from_yaml_dict(yaml.safe_load(EMITTED))
    assert gs.output_hard_muted_and_wired(
        view, 0, mute_name="as_out0_commission_mute", mute_gain_db=MUTE_GAIN
    )
    assert not gs.output_hard_muted_and_wired(
        view, 1, mute_name="as_out1_commission_mute", mute_gain_db=MUTE_GAIN
    )


def test_muted_but_unwired_fails_closed():
    graph = {
        "filters": {
            "as_out0_commission_mute": {
                "type": "Gain",
                "parameters": {"gain": -120.0, "mute": True},
            }
        },
        "pipeline": [],  # defined, never wired
    }
    view = gs.view_from_camilla_dict(graph)
    assert not gs.output_hard_muted_and_wired(
        view, 0, mute_name="as_out0_commission_mute", mute_gain_db=MUTE_GAIN
    )


def test_flat_graph_with_no_mutes_fails_closed():
    # Without commission mutes, a flat graph can never be proven safe for a tweeter.
    flat = "filters:\n  flat:\n    type: Gain\n    parameters: { gain: 0.0 }\npipeline:\n  - type: Filter\n    channels: [0, 1]\n    names: [flat]\n"
    view = gs.view_from_yaml_dict(yaml.safe_load(flat))
    assert view.parsed_ok
    assert not gs.output_hard_muted_and_wired(
        view, 1, mute_name="as_out1_commission_mute", mute_gain_db=MUTE_GAIN
    )
    assert not gs.pipeline_contains_chain(
        view,
        channels={1},
        required_names=("as_tweeter_protective_hp", "as_tweeter_startup_limiter"),
    )


def test_bool_is_never_a_channel_in_any_adapter():
    # `bool` subclasses `int`.
    bool_channel = {"pipeline": [{"type": "Filter", "channels": [True], "names": ["m"]}]}
    assert not gs.pipeline_contains_chain(
        gs.view_from_camilla_dict(bool_channel), channels={1}, required_names=("m",)
    )
    assert not gs.pipeline_contains_chain(
        gs.view_from_yaml_dict(bool_channel), channels={1}, required_names=("m",)
    )


def test_none_in_names_is_dropped_not_stringified():
    camilla = {"pipeline": [{"type": "Filter", "channels": [0], "names": [None, "m"]}]}
    view = gs.view_from_camilla_dict(camilla)
    assert gs.pipeline_contains_chain(view, channels={0}, required_names=("m",))
    assert not gs.pipeline_contains_chain(view, channels={0}, required_names=("None",))


def test_view_from_yaml_dict_matches_other_adapters_on_emitted():
    view = gs.view_from_yaml_dict(yaml.safe_load(EMITTED))
    assert view.parsed_ok
    assert gs.output_hard_muted_and_wired(
        view, 0, mute_name="as_out0_commission_mute", mute_gain_db=MUTE_GAIN
    )
    assert gs.pipeline_contains_chain(
        view,
        channels={1},
        required_names=("as_tweeter_protective_hp", "as_tweeter_startup_limiter"),
    )


def test_view_from_yaml_dict_is_list_only_unlike_camilla_dict():
    # runtime_contract must keep this adapter, not the camilla-dict one that reads the sugar.
    sugar = {
        "filters": {"m": {"type": "Gain", "parameters": {"gain": 0.0}}},
        "pipeline": [{"type": "Filter", "channel": 1, "names": ["m"]}],
    }
    assert not gs.pipeline_contains_chain(
        gs.view_from_yaml_dict(sugar), channels={1}, required_names=("m",)
    )
    listed = {
        "filters": {"m": {"type": "Gain", "parameters": {"gain": 0.0}}},
        "pipeline": [{"type": "Filter", "channels": [1], "names": ["m"]}],
    }
    assert gs.pipeline_contains_chain(
        gs.view_from_yaml_dict(listed), channels={1}, required_names=("m",)
    )
    assert gs.pipeline_contains_chain(
        gs.view_from_camilla_dict(sugar), channels={1}, required_names=("m",)
    )


def test_view_from_yaml_dict_fails_closed_on_non_dict():
    # runtime_contract checks for a dict first, but another caller may not.
    assert not gs.view_from_yaml_dict(None).parsed_ok
    assert not gs.view_from_yaml_dict(["a", "b"]).parsed_ok  # a list document
    assert not gs.view_from_yaml_dict("scalar").parsed_ok


TWEETER_CH = 1
HP_NAME = "as_tweeter_protective_hp"
LIMITER_NAME = "as_tweeter_startup_limiter"
CLIP_CEILING = -12.0


def _tweeter_view(
    *,
    hp_params: dict | None = None,
    limiter_params: dict | None = None,
    include_hp: bool = True,
    include_limiter: bool = True,
    wired: bool = True,
) -> gs.GraphView:
    hp_params = (
        {"type": "LinkwitzRileyHighpass", "freq": 1600.0, "order": 4}
        if hp_params is None
        else hp_params
    )
    limiter_params = (
        {"clip_limit": -12.0, "soft_clip": True}
        if limiter_params is None
        else limiter_params
    )
    filters: dict = {}
    names: list[str] = []
    if include_hp:
        filters[HP_NAME] = {"type": "BiquadCombo", "parameters": hp_params}
        names.append(HP_NAME)
    if include_limiter:
        filters[LIMITER_NAME] = {"type": "Limiter", "parameters": limiter_params}
        names.append(LIMITER_NAME)
    pipeline = (
        [{"type": "Filter", "channels": [TWEETER_CH], "names": names}]
        if wired and names
        else []
    )
    return gs.view_from_camilla_dict({"filters": filters, "pipeline": pipeline})


def _guard(view: gs.GraphView) -> bool:
    return gs.tweeter_guard_present(
        view,
        channels={TWEETER_CH},
        hp_name=HP_NAME,
        limiter_name=LIMITER_NAME,
        limiter_clip_ceiling_db=CLIP_CEILING,
    )


def test_tweeter_guard_accepts_exact_emitter_values():
    assert _guard(_tweeter_view())


def test_tweeter_guard_loose_tolerances_accepted():
    assert _guard(  # any positive Fc
        _tweeter_view(hp_params={"type": "LinkwitzRileyHighpass", "freq": 800.0, "order": 4})
    )
    assert _guard(  # order >= 2
        _tweeter_view(hp_params={"type": "LinkwitzRileyHighpass", "freq": 1600.0, "order": 2})
    )
    assert _guard(  # no order
        _tweeter_view(hp_params={"type": "LinkwitzRileyHighpass", "freq": 1600.0})
    )
    assert _guard(  # below the ceiling
        _tweeter_view(limiter_params={"clip_limit": -20.0, "soft_clip": True})
    )
    assert _guard(  # at the ceiling
        _tweeter_view(limiter_params={"clip_limit": -12.0, "soft_clip": True})
    )


def test_tweeter_guard_loose_differs_from_strict():
    view = _tweeter_view(
        hp_params={"type": "LinkwitzRileyHighpass", "freq": 800.0, "order": 2},
        limiter_params={"clip_limit": -20.0, "soft_clip": True},
    )
    assert _guard(view)
    assert not gs.filter_param_matches(
        view,
        HP_NAME,
        filter_type="BiquadCombo",
        params={"type": "LinkwitzRileyHighpass", "freq": 1600.0, "order": 4},
    )


def test_tweeter_guard_rejects_bad_highpass():
    assert not _guard(  # Fc is not positive
        _tweeter_view(hp_params={"type": "LinkwitzRileyHighpass", "freq": 0.0, "order": 4})
    )
    assert not _guard(
        _tweeter_view(hp_params={"type": "LinkwitzRileyHighpass", "freq": -100.0, "order": 4})
    )
    assert not _guard(  # order below 2
        _tweeter_view(hp_params={"type": "LinkwitzRileyHighpass", "freq": 1600.0, "order": 1})
    )
    assert not _guard(  # wrong biquad sub-type
        _tweeter_view(hp_params={"type": "LinkwitzRileyLowpass", "freq": 1600.0, "order": 4})
    )
    assert not _guard(_tweeter_view(include_hp=False))


def test_tweeter_guard_rejects_bad_limiter():
    assert not _guard(  # above the ceiling
        _tweeter_view(limiter_params={"clip_limit": -6.0, "soft_clip": True})
    )
    assert not _guard(  # no clip_limit
        _tweeter_view(limiter_params={"soft_clip": False})
    )
    assert not _guard(_tweeter_view(include_limiter=False))


def test_tweeter_guard_rejects_unwired():
    assert not _guard(_tweeter_view(wired=False))


def test_tweeter_guard_fails_closed_on_unparsed_view():
    assert not _guard(gs.view_from_camilla_dict(None))
