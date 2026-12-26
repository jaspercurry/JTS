# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Canonical music-source metadata: the cross-cutting facts that mux, volume and
the web pages share, one declaration per source."""
from __future__ import annotations

from dataclasses import dataclass
from enum import Enum


class Source(str, Enum):
    AIRPLAY = "airplay"
    SPOTIFY = "spotify"
    BLUETOOTH = "bluetooth"
    USBSINK = "usbsink"
    IDLE = "idle"


class VolumeMode(str, Enum):
    CAMILLA_MASTER = "camilla_master"
    PUSH = "push"


@dataclass(frozen=True)
class MusicSourceSpec:
    id: Source
    fanin_label: str
    volume_mode: VolumeMode
    display_name: str


MUSIC_SOURCE_SPECS: tuple[MusicSourceSpec, ...] = (
    MusicSourceSpec(
        id=Source.SPOTIFY,
        fanin_label="spotify",
        volume_mode=VolumeMode.PUSH,
        display_name="Spotify",
    ),
    MusicSourceSpec(
        id=Source.AIRPLAY,
        fanin_label="airplay",
        volume_mode=VolumeMode.CAMILLA_MASTER,
        display_name="AirPlay",
    ),
    MusicSourceSpec(
        id=Source.BLUETOOTH,
        fanin_label="bluealsa",
        volume_mode=VolumeMode.CAMILLA_MASTER,
        display_name="Bluetooth",
    ),
    MusicSourceSpec(
        id=Source.USBSINK,
        fanin_label="usbsink",
        volume_mode=VolumeMode.CAMILLA_MASTER,
        display_name="USB Audio",
    ),
)

MUSIC_SOURCES: tuple[Source, ...] = tuple(spec.id for spec in MUSIC_SOURCE_SPECS)
# mux's ``active_source`` carries these, plus "idle" and, while a measurement holds
# the fan-in test lease, that lane's label.
MUSIC_SOURCE_VALUES: frozenset[str] = frozenset(
    source.value for source in MUSIC_SOURCES
)
SOURCE_SPECS: dict[Source, MusicSourceSpec] = {
    spec.id: spec for spec in MUSIC_SOURCE_SPECS
}
SOURCE_TO_FANIN_LABEL: dict[Source, str] = {
    spec.id: spec.fanin_label for spec in MUSIC_SOURCE_SPECS
}


def volume_mode(source: Source) -> VolumeMode:
    if source == Source.IDLE:
        return VolumeMode.CAMILLA_MASTER
    return SOURCE_SPECS[source].volume_mode
