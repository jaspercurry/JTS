# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The measurement-microphone model registry: which mics JTS knows, and how
to recognise one as measurement-class hardware.

The reconcile pass imports this on boot and hotplug, so its import graph must
stay within the standard library (ADR-0226).
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

# Closed vocabulary.
MIC_TIERS: tuple[str, ...] = ("reference", "consumer", "phone")

# Single source of truth for supported measurement mics: the vendor lookup, the model list and
# the wrong-mic guard read it. Optional `label_aliases` overrides the default (the
# vendor_model) when a mic's OS device label does not contain its vendor model string.
#
# `tier` is the correction-envelope trust tier, one of MIC_TIERS.
#
# `usb_ids` is the device's USB `vid:pid` as the kernel spells it in
# `/proc/asound/<card>/usbid`. USB id, not serial: a UMIK-2's USB serial descriptor is the
# literal "00000" on every unit. An empty tuple means "this project has not measured this
# model's id", never a guess: a wrong id could exclude somebody's voice array.
#
# `sign_convention` is what the VENDOR's file states, and therefore how
# `fetch_vendor_calibration` must parse it: the wrong sign makes the pipeline ADD what it
# should SUBTRACT, an error of exactly twice the file's value (|4.85| dB worst case on the live
# JTS3 UMIK-2 file across 20 Hz-20 kHz). Every entry today is "response": miniDSP by physical
# proof (one UMIK-2's 0° and 90° files differ ~9.4 dB at 20 kHz with the 90° file MORE
# negative, which only a response can be), Dayton by REW's documented cal-file semantics, which
# both vendors publish for.
SUPPORTED_MODELS: dict[str, dict[str, Any]] = {
    "dayton_imm6": {
        "provider": "dayton_audio",
        "vendor_model": "iMM-6",
        "label": "Dayton Audio iMM-6 / iMM-6C",
        "tier": "consumer",
        "sign_convention": "response",
        # Not measured: the iMM-6 is a TRRS mic that enumerates through
        # whatever interface it is plugged into; the iMM-6C is USB-C.
        "usb_ids": (),
    },
    "dayton_umm6": {
        "provider": "dayton_audio",
        "vendor_model": "UMM-6",
        "label": "Dayton Audio UMM-6",
        "tier": "consumer",
        "sign_convention": "response",
        "usb_ids": (),  # not measured by this project
    },
    "minidsp_umik1": {
        "provider": "minidsp",
        "vendor_model": "umik-1",
        "label": "miniDSP UMIK-1",
        "tier": "reference",
        "sign_convention": "response",
        # Deliberately none: the UMIK-1 enumerates as 0d8c:0134, C-Media's
        # generic "USB PnP Audio Device" pair shared with uncalibrated USB
        # mics, so vid:pid would admit a stranger to the stored calibration;
        # and its stream is S24_3LE, which the S32_LE-only wired recorder
        # cannot open. Resolving it needs the USB product string and a
        # per-model capture format.
        "usb_ids": (),
    },
    "minidsp_umik2": {
        "provider": "minidsp",
        "vendor_model": "umik-2",
        "label": "miniDSP UMIK-2",
        "tier": "reference",
        "sign_convention": "response",
        "capture_channels": 2,
        # Either input is valid; pin left for stable evidence identity. Manual:
        # https://www.minidsp.com/images/documents/miniDSP%20UMIK-2-User%20Manual.pdf
        "capture_channel": 0,
        # Read off the live JTS3 unit: ALSA card `UMIK2`,
        # `/proc/asound/UMIK2/usbid` = 2752:002b.
        "usb_ids": ("2752:002b",),
    },
}

# What a measurement-mic calibration file states when nothing says otherwise: the microphone's
# own response, which JTS negates into `correction_db`.
DEFAULT_SIGN_CONVENTION = "response"


def measurement_mic_usb_ids() -> tuple[str, ...]:
    """Every USB ``vid:pid`` this registry declares, in the kernel's spelling. The reconciler
    never selects one of these as the voice/wake input."""
    ids: list[str] = []
    for spec in SUPPORTED_MODELS.values():
        for usb_id in spec.get("usb_ids") or ():
            normalized = str(usb_id).strip().lower()
            if normalized and normalized not in ids:
                ids.append(normalized)
    return tuple(ids)


def read_card_usb_id(card_dir: str | os.PathLike[str]) -> str:
    """The lower-cased USB ``vid:pid`` of one ``/proc/asound`` card, or "".

    Empty means "this card declares no USB id I can read": an absent, I2S or virtual capture
    device exposes no ``usbid`` file at all, and a proc read can fail or return bytes that are
    not UTF-8. One card's unreadable id must not decide anything about another's, and must
    never leave a speaker with no microphone.
    """
    try:
        return (Path(card_dir) / "usbid").read_text().strip().lower()
    except (OSError, ValueError):
        return ""


def mic_tier_for_model(model_key: str | None) -> str:
    """The correction-envelope trust tier of a calibration model key.

    ``None`` (no measurement mic known) resolves to "phone", the most conservative tier: absent
    mic information must never read as "trust it like a reference mic". ``"other"`` (a
    bring-your-own curve) and an unrecognized key resolve to "consumer".
    """
    if model_key is None:
        return "phone"
    if model_key == "other":
        return "consumer"
    spec = SUPPORTED_MODELS.get(model_key)
    if spec is None:
        return "consumer"
    return str(spec["tier"])
