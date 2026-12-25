# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Native-units <-> canonical listening_level maps for each source.

`jasper.volume.volume_coordinator` owns which attenuator carries the canonical
0-100 `listening_level`; observers and the push writer share these conversions.
"""
from __future__ import annotations

from jasper.local_sources.music_sources import Source
from jasper.volume.volume_persistence import REGRESS_SAFE_LOW_PCT

# AirPlay's native map lives in shairport's volume hook,
# deploy/bin/jasper-airplay-volume (ADR-0206), not here.


def listening_level_to_spotify_percent(level: int) -> int:
    return max(0, min(100, int(level)))


def spotify_percent_to_listening_level(pct: int) -> int:
    return max(0, min(100, int(pct)))


# AVRCP's absolute-volume scale is 0..127.
BT_VOLUME_MAX = 127


def bt_volume_to_listening_level(vol: int) -> int:
    v = max(0, min(BT_VOLUME_MAX, int(vol)))
    return round(v * 100.0 / BT_VOLUME_MAX)


class PhoneScale:
    """How a Bluetooth phone's volume scales the level that a person set on the
    speaker, all in percent. See ADR-0503."""

    def __init__(self) -> None:
        self.base = 0.0  # the speaker's level with the phone at 100 %
        self.reading = 0  # the phone's last volume
        self.level = 0  # the level that it gave

    def apply(self, phone: int, level_now: int, *, first: bool) -> int:
        """The speaker's level for a phone at ``phone``. ``base`` follows
        ``level_now`` at a connection's ``first`` reading, and when someone
        else set ``level_now``. Only a move up raises the level."""
        if first or level_now != self.level:
            in_force = phone if first else self.reading
            self.base = min(100.0, level_now * 100 / (in_force or 100))
            if first and not level_now:
                self.base = REGRESS_SAFE_LOW_PCT
        self.level = round(self.base * phone / 100)
        if first or phone <= self.reading:
            self.level = min(self.level, level_now)
        self.reading = phone
        return self.level


def native_to_listening_level(source: Source, native_value: float | int) -> int | None:
    """Map an inbound observation to canonical listening_level units.

    Returns None for a source with no defined native mapping; the caller
    decides how to handle that (observe_source_volume declines it).
    """
    if source == Source.AIRPLAY:
        # shairport's volume hook (deploy/bin/jasper-airplay-volume,
        # ADR-0206) has already mapped AirPlay's dB scale onto this one
        # and dropped its mute sentinel, so AirPlay arrives in
        # listening-level units like USBSINK's. AirPlay is
        # camilla-master, so the carrier sync below moves the ramped
        # master fader; the sender's own slider is still never written
        # (ADR-0176).
        return max(0, min(100, int(native_value)))
    elif source == Source.SPOTIFY:
        return spotify_percent_to_listening_level(int(native_value))
    elif source == Source.BLUETOOTH:
        # VolumeObserver has mapped the phone's 0..127 onto this scale.
        return max(0, min(100, int(native_value)))
    elif source == Source.USBSINK:
        # USB gadget volume_bridge POSTs percent directly. It has already
        # inverted macOS's observed square-root transfer from the gadget
        # mixer's 0-based step index (see volume_bridge._raw_to_pct). Map
        # identity to listening_level — the coordinator doesn't need to
        # know about ALSA mixer units, step indices, or the gadget's dB
        # range.
        return max(0, min(100, int(native_value)))
    else:
        return None
