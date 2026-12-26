# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Composition intent and observed state for the USB gadget. The kernel exposes the
host-side connection state below ``/sys/class/udc``."""
from __future__ import annotations

import os
from pathlib import Path


DEFAULT_UDC_CLASS_DIR = "/sys/class/udc"

# The ALSA card registers once the gadget's uac2 function is composed.
GADGET_CONFIGFS_PATH = "/sys/kernel/config/usb_gadget/jts-usb-audio"
UAC2_CARD_NAME = "UAC2Gadget"
UAC2_CARD_PATH = f"/proc/asound/{UAC2_CARD_NAME}"


def udc_host_connected(
    udc_class_dir: str | os.PathLike[str] = DEFAULT_UDC_CLASS_DIR,
) -> bool:
    """Return whether any UDC reports the USB host as ``configured``.

    Iterates all entries to avoid coupling the control plane to a controller name.
    Missing/unreadable sysfs fails soft to ``False``: absence of evidence must never
    be reported as a connected host.
    """

    root = Path(udc_class_dir)
    try:
        controllers = tuple(root.iterdir())
    except OSError:
        return False
    for controller in controllers:
        try:
            if (controller / "state").read_text().strip().lower() == "configured":
                return True
        except OSError:
            continue
    return False


def network_wanted() -> bool:
    """Return whether the USB management network is wanted.

    Only the exact literal ``disabled`` (case-insensitive) turns it off. The value
    is NOT stripped, matching the shell truth table
    (``deploy/usbsink/jasper-usbgadget-compose.sh``): a whitespace-decorated
    ``" disabled"`` stays enabled on both sides, because a stray space must never
    silently drop the fallback network.
    """

    return os.environ.get("JASPER_USB_NETWORK", "enabled").lower() != "disabled"


def uac2_card_present() -> bool:
    """True iff the composite gadget's uac2 (audio) function is composed — the
    host currently sees JTS as a USB audio device."""
    try:
        return os.path.isdir(UAC2_CARD_PATH)
    except OSError:
        return False


__all__ = [
    "DEFAULT_UDC_CLASS_DIR",
    "GADGET_CONFIGFS_PATH",
    "UAC2_CARD_NAME",
    "UAC2_CARD_PATH",
    "network_wanted",
    "uac2_card_present",
    "udc_host_connected",
]
