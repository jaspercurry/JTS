# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from pathlib import Path

import pytest

from jasper.output.dac import APPLE_USB_C_DONGLE_ID, HIFIBERRY_DAC8X_ID
from jasper.output.classify import (
    OutputCardFact,
    OutputHardwareState,
    classify_output_cards,
    write_state as write_output_hardware_state,
)
from jasper.output.topology_observation import declared_hardware_mismatch
from jasper.output.topology_store import new_topology_draft
from tests.output_topology_fixtures import _topology


def _dac8x_observation() -> OutputHardwareState:
    return classify_output_cards([
        OutputCardFact(
            card_id="sndrpihifiberry",
            label="HiFiBerry DAC8x",
            device_id=HIFIBERRY_DAC8X_ID,
        ),
    ])


def _dac8x_active_topology():
    def group(group_id: str, kind: str, woofer: int, tweeter: int) -> dict:
        return {
            "id": group_id,
            "label": group_id.title(),
            "kind": kind,
            "mode": "active_2_way",
            "channels": [
                {"role": "woofer", "physical_output_index": woofer},
                {"role": "tweeter", "physical_output_index": tweeter},
            ],
        }

    return _topology(
        groups=[group("left", "left", 0, 1), group("right", "right", 2, 3)],
        routing={"main_left_group_id": "left", "main_right_group_id": "right"},
    )


def test_declared_hardware_mismatch_is_none_when_declared_matches_observed() -> None:
    """#2812 B1: an already-declared, already-armed box must not mismatch."""
    assert declared_hardware_mismatch(
        _dac8x_active_topology(), _dac8x_observation()
    ) is None


def test_declared_hardware_mismatch_flags_an_unknown_declared_profile() -> None:
    """A DECLARED (saved) topology naming an unrecognized profile mismatches
    against a real detected one -- ordinary id-comparison behavior, distinct
    from the "nothing has ever been saved" case (see the auto-seed test
    below, and #2812 B2 for why those two are not interchangeable).
    """
    topology = _topology(
        groups=[],
        hardware={
            "device_id": "unknown",
            "device_label": "Unknown output device",
            "physical_output_count": 0,
        },
    )

    mismatch = declared_hardware_mismatch(topology, _dac8x_observation())

    assert mismatch is not None
    assert mismatch["current_label"] == "HiFiBerry DAC8x"
    assert mismatch["current_count"] == 8


def test_declared_hardware_mismatch_cannot_see_new_topology_drafts_auto_seed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """#2812 B2: a never-saved draft auto-seeds FROM ready observed hardware,
    so this function alone reports NO mismatch for a genuinely undeclared
    box.
    """
    path = tmp_path / "output_hardware.json"
    monkeypatch.setenv("JASPER_OUTPUT_HARDWARE_STATE_PATH", str(path))
    observed = _dac8x_observation()
    write_output_hardware_state(observed, path=path)

    draft = new_topology_draft()

    assert draft.hardware.device_id == HIFIBERRY_DAC8X_ID
    assert declared_hardware_mismatch(draft, observed) is None


def test_declared_hardware_mismatch_flags_an_output_count_change() -> None:
    """A declared single dongle vs. a now-attached DAC8x mismatches."""
    topology = _topology(
        groups=[],
        hardware={
            "device_id": APPLE_USB_C_DONGLE_ID,
            "device_label": "Apple USB-C audio adapter",
            "physical_output_count": 2,
        },
    )

    mismatch = declared_hardware_mismatch(topology, _dac8x_observation())

    assert mismatch is not None
    assert mismatch["saved_count"] == 2
    assert mismatch["current_count"] == 8


def test_declared_hardware_mismatch_is_none_with_nothing_observed() -> None:
    """With no hardware observed there is nothing to compare yet."""
    assert declared_hardware_mismatch(_dac8x_active_topology(), None) is None
