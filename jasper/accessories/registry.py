# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Known third-party HID remote profiles and keycode to control mappings.

A normal evdev remote is one ``KNOWN_PROFILES`` entry. Hardware that needs
vendor feature reports, LED feedback or a real mic extends the profile
metadata first, then adds a narrow adapter task in the bridge process.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Literal, Mapping, Union

from .constants import (
    WIIM_REMOTE_2_MIC_DEVICE,
    WIIM_REMOTE_2_NAME_RE,
    WIIM_REMOTE_2_SOURCE_ID,
)


# evdev keycodes; the full list is in linux/input-event-codes.h.
KEY_MUTE = 113
KEY_VOLUMEDOWN = 114
KEY_VOLUMEUP = 115
KEY_PREVIOUSSONG = 165
KEY_NEXTSONG = 163
KEY_PLAYPAUSE = 164
KEY_SEARCH = 217

RemoteMicStatus = Literal[
    "none", "not_exposed", "reserved", "linux_audio", "adapter",
]


@dataclass(frozen=True)
class KeyAction:
    """One HID keycode → one HTTP call against jasper-control. An empty body dict
    means no body."""

    method: str
    path: str
    body: dict
    # Sum the events inside the bridge's coalesce window into one POST. For
    # rotation encoders, which emit one event per detent at ~20 Hz.
    coalesce: bool = False


@dataclass(frozen=True)
class TapAction:
    """One HID keycode → tap-count-dependent HTTP calls.

    Every single tap waits `window_ms` before its call fires, so use KeyAction for
    an "I need this now" action such as mute.
    """

    on_single: KeyAction
    on_double: KeyAction | None = None
    on_triple: KeyAction | None = None
    # ms. Too short drops human double/triple taps on BT HID, where knob
    # springback delays the next press; too long makes a single tap feel laggy.
    window_ms: int = 400


@dataclass(frozen=True)
class HoldAction:
    """One HID keycode press/release pair → two HTTP calls, for a deliberate "hold
    while active" control such as the WiiM voice button.
    """

    on_press: KeyAction
    on_release: KeyAction


Action = Union[KeyAction, TapAction, HoldAction]


@dataclass(frozen=True)
class RemoteIdentity:
    """Stable matchers for one remote profile. Bluetooth HID devices often expose
    other IDs than over USB, so a profile may also match by advertised name.
    """

    usb_ids: tuple[tuple[int, int], ...]
    bt_name_regexes: tuple[str, ...] = ()

    def matches_usb(self, vendor_id: int, product_id: int) -> bool:
        return (vendor_id, product_id) in self.usb_ids

    def matches_name(self, name: str) -> bool:
        import re

        if not name:
            return False
        return any(re.search(pattern, name) for pattern in self.bt_name_regexes)


@dataclass(frozen=True)
class RemoteMicSupport:
    """Whether the remote exposes a standard Linux capture device, or needs a
    profile-specific adapter that publishes a manual mic source. The HID bridge does
    not consume audio.
    """

    status: RemoteMicStatus = "none"
    detail: str = "No remote microphone integration."
    capture_profile_id: str | None = None
    device: str | None = None
    # The unit whose process RUNS the adapter: the always-on HID bridge (ADR-0225),
    # so jasper-accessory-reconcile never enables, disables or stops it.
    adapter_host_service: str | None = None


@dataclass(frozen=True)
class RemoteProfile:
    """A supported evdev-backed HID remote or knob."""

    id: str
    name: str
    identity: RemoteIdentity
    keymap: Mapping[int, Action]
    mic: RemoteMicSupport = field(default_factory=RemoteMicSupport)


# Anticater VK-01 Desktop Volume Knob (USB-C / BT 5.1 HID).
# Factory keymap: rotate = vol ±, click sends KEY_MUTE. A long press looks like a
# tap on the wire (the firmware emits a ~3 ms press+release regardless of hold
# duration), so it has no entry here.
#
# The click's KEY_MUTE is only a button id: single = play/pause, double = next,
# triple = previous.
VK01 = RemoteProfile(
    id="anticater_vk01",
    name="Anticater VK-01",
    identity=RemoteIdentity(
        usb_ids=((0x514C, 0x8850),),
        # Per the manual. Some firmware revs lowercase it.
        bt_name_regexes=(r"(?i)anticater",),
    ),
    keymap={
        KEY_VOLUMEUP: KeyAction(
            "POST", "/volume/adjust", {"delta_percent": 2}, coalesce=True,
        ),
        KEY_VOLUMEDOWN: KeyAction(
            "POST", "/volume/adjust", {"delta_percent": -2}, coalesce=True,
        ),
        KEY_MUTE: TapAction(
            on_single=KeyAction("POST", "/transport/toggle", {}),
            on_double=KeyAction("POST", "/transport/next", {}),
            on_triple=KeyAction("POST", "/transport/previous", {}),
        ),
    },
    mic=RemoteMicSupport(
        status="reserved",
        detail=(
            "No standard Linux audio capture device observed for the "
            "tested VK-01. The profile reserves a remote-mic slot for "
            "variants that expose one through ALSA, Bluetooth, or a "
            "future vendor adapter."
        ),
    ),
)


# WiiM Voice Remote 2 (BLE HID over GATT). Captured with Linux evdev:
#   - Consumer Control: volume, play/pause, next, previous, mute; voice as
#     KEY_SEARCH
#   - Keyboard: input/source as KEY_BACK, which has no JTS meaning yet
WIIM_REMOTE_2 = RemoteProfile(
    id="wiim_remote_2",
    name="WiiM Remote 2",
    identity=RemoteIdentity(
        usb_ids=((0x2717, 0x32B9),),
        bt_name_regexes=(WIIM_REMOTE_2_NAME_RE,),
    ),
    keymap={
        KEY_VOLUMEUP: KeyAction(
            "POST", "/volume/adjust", {"delta_percent": 2}, coalesce=True,
        ),
        KEY_VOLUMEDOWN: KeyAction(
            "POST", "/volume/adjust", {"delta_percent": -2}, coalesce=True,
        ),
        KEY_PLAYPAUSE: KeyAction("POST", "/transport/toggle", {}),
        KEY_NEXTSONG: KeyAction("POST", "/transport/next", {}),
        KEY_PREVIOUSSONG: KeyAction("POST", "/transport/previous", {}),
        KEY_MUTE: KeyAction("POST", "/volume/mute", {}),
        KEY_SEARCH: HoldAction(
            on_press=KeyAction(
                "POST", "/session/start", {"source": "wiim_remote_2"},
            ),
            on_release=KeyAction("POST", "/session/end", {}),
        ),
    },
    mic=RemoteMicSupport(
        status="adapter",
        capture_profile_id=WIIM_REMOTE_2_SOURCE_ID,
        device=WIIM_REMOTE_2_MIC_DEVICE,
        adapter_host_service="jasper-input.service",
        detail=(
            "The remote has a built-in MEMS mic exposed as a HID-over-GATT "
            "voice report, not a standard Linux capture device. The "
            "wiim_remote_mic adapter task inside jasper-input decodes that "
            "stream and forwards it to the wiim_remote_2 manual mic source."
        ),
    ),
)


KNOWN_PROFILES: list[RemoteProfile] = [VK01, WIIM_REMOTE_2]


def adapter_mic_profiles() -> tuple[RemoteProfile, ...]:
    return tuple(
        profile for profile in KNOWN_PROFILES
        if profile.mic.status == "adapter"
        and profile.mic.capture_profile_id
        and profile.mic.device
        and profile.mic.adapter_host_service
    )


def lookup(vendor_id: int, product_id: int) -> RemoteProfile | None:
    for profile in KNOWN_PROFILES:
        if profile.identity.matches_usb(vendor_id, product_id):
            return profile
    return None


def lookup_by_name(name: str) -> RemoteProfile | None:
    """Fallback when the VID/PID lookup misses: over BT-HID the kernel exposes the
    IDs of the device's HID descriptor, and the VK-01 reuses Apple's Magic Mouse
    IDs."""
    for profile in KNOWN_PROFILES:
        if profile.identity.matches_name(name):
            return profile
    return None
