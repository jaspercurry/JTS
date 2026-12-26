# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Data shapes shared across the bluetooth package."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any


# Fragments for substring matching on the full 128-bit UUIDs that BlueZ
# reports. Anything else gets the generic icon and the default handler.
UUID_A2DP_SINK = "0000110b-"     # Audio Sink (Pi-as-speaker source)
UUID_A2DP_SOURCE = "0000110a-"   # Audio Source (rare for us)
UUID_HFP_HF = "0000111e-"        # Hands-Free
UUID_HID = "00001124-"           # Human Interface Device (BR/EDR HID)
UUID_HOGP = "00001812-"          # HID over GATT (BLE HID)
UUID_BATTERY = "0000180f-"       # BLE Battery Service
UUID_BATTERY_LEVEL = "00002a19-" # BLE Battery Level characteristic
ADAPTER_NOT_READY_CODE = "adapter_not_ready"


@dataclass(frozen=True)
class BluetoothActionResult:
    ok: bool
    message: str
    code: str | None = None


def adapter_not_ready_result() -> BluetoothActionResult:
    return BluetoothActionResult(
        False,
        "Turn Bluetooth on to manage devices.",
        ADAPTER_NOT_READY_CODE,
    )


def variant_value(value: Any) -> Any:
    """Unwrap a dbus-next Variant; a plain value passes through."""
    return getattr(value, "value", value)


def is_hid_uuids(uuids: list[str]) -> bool:
    """Whether this UUID set indicates a HID accessory (knob, keyboard, mouse,
    remote). Both UUIDs: the VK-01 advertises HOGP only, not classic HID."""
    haystack = " ".join(uuids).lower()
    return UUID_HID in haystack or UUID_HOGP in haystack


def _icon_for(class_of_device: int, uuids: list[str], icon_hint: str) -> str:
    """A UI icon slug: BlueZ's own `Icon` property, else one derived from the
    UUIDs and the class of device."""
    if icon_hint:
        return icon_hint
    uu = " ".join(uuids).lower()
    if UUID_HID in uu or UUID_HOGP in uu:
        return "input-keyboard"
    if UUID_A2DP_SINK in uu or UUID_A2DP_SOURCE in uu or UUID_HFP_HF in uu:
        return "audio-headphones"
    # Major device class from CoD (bits 8..12).
    major = (class_of_device >> 8) & 0x1F
    if major == 0x01:  # computer
        return "computer"
    if major == 0x02:  # phone
        return "phone"
    if major == 0x04:  # audio/video
        return "audio-card"
    if major == 0x05:  # peripheral (HID)
        return "input-keyboard"
    return "device"


_MAC_ALIAS_RE = r"^[0-9A-Fa-f]{2}(?:[-:][0-9A-Fa-f]{2}){5}$"


def _real_name(raw_name: str, raw_alias: str) -> str:
    """The device's friendly name, or "" when it has none.

    BlueZ fills `Alias` with a MAC-shaped string (`AA-BB-CC-DD-EE-FF`) when the
    remote has broadcast no name.
    """
    import re

    name = (raw_name or "").strip()
    alias = (raw_alias or "").strip()
    if name and not re.match(_MAC_ALIAS_RE, name):
        return name
    if alias and not re.match(_MAC_ALIAS_RE, alias):
        return alias
    return ""


@dataclass(frozen=True)
class BluetoothDevice:
    """One BT device as seen by the adapter."""

    path: str          # /org/bluez/hci0/dev_AA_BB_CC_DD_EE_FF
    address: str       # AA:BB:CC:DD:EE:FF
    name: str          # "" if the remote broadcast no friendly name
    icon: str          # one of: computer / phone / audio-card /
                       # audio-headphones / input-keyboard / device
    class_of_device: int
    rssi: int | None   # -dBm, or None when not currently seen
    battery: int | None  # 0..100 percent, or None if device doesn't
                         # advertise org.bluez.Battery1
    battery_capable: bool  # advertises BLE Battery Service UUID
    paired: bool
    connected: bool
    services_resolved: bool
    trusted: bool
    uuids: list[str]   # advertised service UUIDs

    @classmethod
    def from_props(
        cls,
        path: str,
        device_props: dict[str, Any],
        battery_props: dict[str, Any] | None = None,
    ) -> "BluetoothDevice":
        def _v(d, k, default=None):
            v = d.get(k)
            return getattr(v, "value", v) if v is not None else default

        uuids_raw = _v(device_props, "UUIDs", []) or []
        uuids = [str(u) for u in uuids_raw]
        battery = None
        if battery_props is not None:
            raw_pct = _v(battery_props, "Percentage")
            if raw_pct is not None:
                try:
                    battery = max(0, min(100, int(raw_pct)))
                except (TypeError, ValueError):
                    battery = None
        return cls(
            path=path,
            address=_v(device_props, "Address", "") or "",
            name=_real_name(
                _v(device_props, "Name", "") or "",
                _v(device_props, "Alias", "") or "",
            ),
            icon=_icon_for(
                _v(device_props, "Class", 0) or 0,
                [str(u) for u in uuids_raw],
                _v(device_props, "Icon", "") or "",
            ),
            class_of_device=int(_v(device_props, "Class", 0) or 0),
            rssi=_v(device_props, "RSSI"),
            battery=battery,
            battery_capable=UUID_BATTERY in " ".join(uuids).lower(),
            paired=bool(_v(device_props, "Paired", False)),
            connected=bool(_v(device_props, "Connected", False)),
            services_resolved=bool(_v(device_props, "ServicesResolved", False)),
            trusted=bool(_v(device_props, "Trusted", False)),
            uuids=uuids,
        )

    def to_json(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "address": self.address,
            "name": self.name,
            "icon": self.icon,
            "class": self.class_of_device,
            "rssi": self.rssi,
            "battery": self.battery,
            "batteryCapable": self.battery_capable,
            "paired": self.paired,
            "connected": self.connected,
            "servicesResolved": self.services_resolved,
            "trusted": self.trusted,
            "hid": is_hid_uuids(self.uuids),
        }
