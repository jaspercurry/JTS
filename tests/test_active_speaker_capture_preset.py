# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""One preset resolver, and the SPL stop read from its answer."""

from types import SimpleNamespace

import pytest

from jasper.active_speaker.declaration.commission_preset import (
    CommissionPresetResolutionError, commissioning_spl_ceiling_db, resolve_commission_preset,
)
from jasper.active_speaker.declaration.crossover_preview import build_crossover_preview
from tests.active_speaker_fixtures import mono_output_topology, standard_design_draft


def test_the_preset_is_the_one_the_declaration_compiles_to() -> None:
    topology = mono_output_topology()
    preview = build_crossover_preview(standard_design_draft(topology))

    preset = resolve_commission_preset(topology, preview)

    assert preset.preset_id == f"preview-{topology.topology_id}-2way"
    assert [region.fc_hz for region in preset.crossover_regions] == [
        crossover["proposed_frequency_hz"] for crossover in preview["groups"][0]["crossovers"]]


@pytest.mark.parametrize("preview", [None, {}, build_crossover_preview({})], ids=["none", "empty", "blocked"])
def test_an_active_box_without_a_ready_preview_gets_no_preset(preview) -> None:
    """Never a preset of another box's drivers."""
    with pytest.raises(CommissionPresetResolutionError) as refused:
        resolve_commission_preset(mono_output_topology(), preview)

    assert [issue["code"] for issue in refused.value.issues] == ["crossover_preview_not_ready"]


@pytest.mark.parametrize("declared,stop", [(82.5, 82.5), (float("nan"), None), (float("inf"), None), (None, None), ("loud", None)])
def test_the_commissioning_ceiling_is_the_presets_own_finite_declaration(declared, stop) -> None:
    """The stop is a hard one: no ceiling at all rather than a bogus number."""
    preset = SimpleNamespace(safety=SimpleNamespace(max_commissioning_level_db_spl=declared))
    if stop is None:
        with pytest.raises(ValueError):
            commissioning_spl_ceiling_db(preset)
    else:
        assert commissioning_spl_ceiling_db(preset) == stop
