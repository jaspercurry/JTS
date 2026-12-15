# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from pathlib import Path
import re


ROOT = Path(__file__).resolve().parents[1]
SYSTEMD = ROOT / "deploy/systemd"
SLICE = SYSTEMD / "jts-audio.slice"

EXPECTED = {
    "bluealsa-aplay",
    "jasper-camilla-crossover",
    "jasper-camilla",
    "jasper-fanin",
    "jasper-outputd",
    "jasper-snapclient",
    "jasper-snapserver",
    "librespot",
    "shairport-sync",
}


def _audio_slice_members() -> set[str]:
    members = {
        path.stem
        for path in SYSTEMD.glob("*.service")
        if any(line.strip() == "Slice=jts-audio.slice" for line in path.read_text().splitlines())
    }
    for dropin in SYSTEMD.glob("*.service.d/*.conf"):
        if any(
            line.strip() == "Slice=jts-audio.slice"
            for line in dropin.read_text().splitlines()
        ):
            members.add(dropin.parent.name.removesuffix(".service.d"))
    return members


def _named_audio_units(text: str) -> set[str]:
    return set(re.findall(
        r"\b(?:jasper-[a-z0-9-]+|shairport-sync|librespot|bluealsa-aplay)\b",
        text,
    ))


def test_slice_header_names_every_member() -> None:
    assert _audio_slice_members() == EXPECTED
    header = SLICE.read_text().split("[Unit]", 1)[0]
    assert _named_audio_units(header) == EXPECTED
