# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The emitter and the runtime verifier spell protection filters the same way."""

from __future__ import annotations

import yaml as yaml_lib

from jasper.active_speaker import camilla_names as names
from jasper.active_speaker.camilla_yaml.topology import audible_outputs_for_role
from jasper.active_speaker.profile import ActiveSpeakerPreset
from jasper.active_speaker.runtime_contract import (
    NO_BASS_EXTENSION_PROFILE_SUMMARY,
    classify_camilla_graph as _classify_camilla_graph,
)

from tests.test_active_speaker_profile import _two_way_preset
from tests.test_active_speaker_runtime_contract import _active_yaml
from tests.active_speaker_fixtures import _active_topology


def classify_camilla_graph(*args, **kwargs):
    kwargs.setdefault("bass_profile_summary", NO_BASS_EXTENSION_PROFILE_SUMMARY)
    return _classify_camilla_graph(*args, **kwargs)


def test_canonical_names_appear_in_the_emitted_commissioning_config():
    # A tweeter-audible per-driver commissioning config must literally contain
    # the shared names. If the emitter ever renames a filter without updating
    # them, this assertion fails — instead of a verifier silently looking for a
    # filter that no longer exists.
    text = _active_yaml("mono", 2, {1})  # mono 2-way: woofer=0, tweeter=1
    assert names.protective_tweeter_hp_name("tweeter") in text
    assert names.driver_limiter_name("tweeter") in text
    assert names.output_commission_mute_name(1) in text


def test_the_runtime_verifier_rejects_a_renamed_tweeter_guard():
    topology = _active_topology("mono", "active_2_way")
    preset = ActiveSpeakerPreset.from_mapping(_two_way_preset("mono"))
    tweeter = set(audible_outputs_for_role(preset, "tweeter"))
    text = _active_yaml("mono", 2, tweeter)

    assert classify_camilla_graph(topology=topology, text=text).allowed is True

    # Tamper: rename the protective-high-pass filter (definition + every pipeline
    # wiring) so the canonical name no longer exists in the graph.
    hp = names.protective_tweeter_hp_name("tweeter")
    parsed = yaml_lib.safe_load(text)
    parsed["filters"]["as_tweeter_renamed_hp"] = parsed["filters"].pop(hp)
    for step in parsed.get("pipeline", []):
        wired = step.get("names")
        if isinstance(wired, list):
            step["names"] = [
                "as_tweeter_renamed_hp" if n == hp else n for n in wired
            ]
    renamed = yaml_lib.safe_dump(parsed)

    assert classify_camilla_graph(topology=topology, text=renamed).allowed is False
