# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""One package-owned microphone/AEC observation snapshot."""
from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

from jasper.audio_measurement.mic import identity as mic_identity
from jasper.aec.reconcile.observe import observe
from jasper.mics import xvf3800
from tests.aec.test_aec_reconcile import _write_card, _write_usb_card


UMIK2_USB_ID = mic_identity.SUPPORTED_MODELS["minidsp_umik2"]["usb_ids"][0]
XVF_USB_ID = xvf3800.USB_VID_PIDS[0]


def _run(tmp_path: Path, *cards: str) -> frozenset[str]:
    return observe(
        {"JASPER_MIC_DEVICE_CANDIDATES": ",".join(cards)},
        tmp_path / "asound", lambda _message: None,
    ).measurement_cards


def _umik_array_and_i2s(asound: Path) -> None:
    _write_usb_card(asound.parent, "UMIK2", UMIK2_USB_ID, channels=1)
    _write_usb_card(asound.parent, "Array", XVF_USB_ID, channels=6)
    _write_card(asound.parent, card="I2S", channels=2)


def _hand_written_usbid(asound: Path) -> None:
    # The kernel writes %04x:%04x; a hand-made fixture may not.
    _write_card(asound.parent, card="UMIK2", channels=1)
    (asound / "UMIK2" / "usbid").write_text(f"  {UMIK2_USB_ID.upper()}  \n")


def _undecodable_spare_usbid(asound: Path) -> None:
    _write_usb_card(asound.parent, "UMIK2", UMIK2_USB_ID, channels=1)
    _write_card(asound.parent, card="SPARE", channels=2)
    (asound / "SPARE" / "usbid").write_bytes(b"\xff\xfe\n")


@pytest.mark.parametrize(
    ("stage", "cards", "expected"),
    [
        # An over-broad filter leaves the speaker deaf, which is worse than
        # not excluding an instrument.
        (_umik_array_and_i2s, ("Array", "UMIK2", "I2S", "Absent"), {"UMIK2"}),
        # No usbid file at all: an absent card is named, never classified.
        (lambda asound: None, ("Array", "UMIK2"), set()),
        (_hand_written_usbid, ("UMIK2",), {"UMIK2"}),
        # One card's unreadable id decides nothing about another's.
        (_undecodable_spare_usbid, ("UMIK2", "SPARE"), {"UMIK2"}),
    ],
    ids=("registered-only", "never-enumerated", "hand-written-usbid", "undecodable-usbid"),
)
def test_exactly_the_present_registered_cards_are_measurement_cards(
    tmp_path: Path,
    stage: Callable[[Path], None],
    cards: tuple[str, ...],
    expected: set[str],
) -> None:
    stage(tmp_path / "asound")

    assert _run(tmp_path, *cards) == expected


def test_each_owner_is_observed_once(tmp_path: Path, monkeypatch) -> None:
    import importlib
    from collections import Counter

    observation = importlib.import_module("jasper.aec.reconcile.observe")
    calls = Counter()
    profile = xvf3800.detect_runtime_profile(asound_root=tmp_path / "asound")

    def mic(**kwargs):
        calls["mic"] += 1
        return profile

    def accessories():
        calls["accessories"] += 1
        return ("remote",)

    monkeypatch.setattr(observation.xvf3800, "detect_runtime_profile", mic)
    monkeypatch.setattr(observation, "read_accessory_mic_sources", accessories)
    facts = observation.observe({}, tmp_path / "asound", lambda _message: None)
    assert calls == {"mic": 1, "accessories": 1}
    assert facts.mic is profile
    assert facts.accessory_sources == ("remote",)
