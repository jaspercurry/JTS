# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Read the input owners once before a reconcile pass changes runtime state."""
from __future__ import annotations

import re
import time
from dataclasses import dataclass
from pathlib import Path
from collections.abc import Mapping

from jasper.accessories.mic_env import read_accessory_mic_sources
from jasper.audio_measurement.mic_identity import measurement_mic_usb_ids, read_card_usb_id
from jasper.mics import xvf3800


@dataclass(frozen=True)
class Observation:
    mic: xvf3800.RuntimeProfile | None
    channels: Mapping[str, int | None]
    measurement_cards: frozenset[str]
    accessory_sources: tuple[str, ...]
    accessory_status: str


def card_id(spec: str) -> str:
    match = re.search(r"CARD=([^,]+)", spec) or re.match(r"(?:hw|plughw):([^,]+)", spec)
    return match.group(1) if match else spec


# udev reconciles on a card's controlC* add, which snd-usb-audio publishes a moment
# before the card's stream0. A card directory without stream0 is still registering, not
# absent: a pass that read that gap would park voice, and nothing would re-run it.
CARD_SETTLE_BUDGET_SEC = 3.0
CARD_SETTLE_POLL_SEC = 0.1


def _await_card_registration(cards: tuple[str, ...], asound_root: Path, log) -> None:
    def registering() -> list[str]:
        return [
            card for card in dict.fromkeys(cards)
            if card and (asound_root / card).is_dir()
            and not (asound_root / card / "stream0").is_file()
        ]

    pending = waited = registering()
    if not pending:
        return
    started = time.monotonic()
    while pending and time.monotonic() < started + CARD_SETTLE_BUDGET_SEC:
        time.sleep(CARD_SETTLE_POLL_SEC)
        pending = registering()
    log(
        f"event=aec_reconcile.mic_card_registering cards={','.join(pending) or '-'} "
        f"state={'timeout' if pending else 'settled' if all((asound_root / c / 'stream0').is_file() for c in waited) else 'removed'} "
        f"waited_ms={int((time.monotonic() - started) * 1000)}"
    )


def observe(values: Mapping[str, str], asound_root: Path, log) -> Observation:
    named = (
        *xvf3800.ALSA_CARD_NAMES,
        *(card_id(value) for value in values.get("JASPER_MIC_DEVICE_CANDIDATES", "").replace(",", " ").split()),
        card_id(values.get("JASPER_AEC_MIC_DEVICE", "")),
    )
    _await_card_registration(named, asound_root, log)
    mic = None
    try:
        mic = xvf3800.detect_runtime_profile(asound_root=asound_root)
    except (OSError, ValueError) as exc:
        log(f"event=aec_reconcile.mic_profile status=failed error={exc}")
    cards = dict.fromkeys((*named, mic.alsa_card_name if mic else ""))
    channels = {}
    measurement = set()
    registered = None
    for card in cards:
        if not card:
            continue
        stream = asound_root / card / "stream0"
        if not stream.is_file():
            continue
        channels[card] = (
            mic.capture_channels if mic and card == mic.alsa_card_name
            else xvf3800.capture_channels_for_card(card, asound_root=asound_root)
        )
        usb_id = read_card_usb_id(asound_root / card)
        if usb_id:
            if registered is None:
                try:
                    registered = set(measurement_mic_usb_ids())
                except (OSError, ValueError) as exc:
                    registered = set()
                    log(f"event=aec_reconcile.measurement_registry status=failed error={exc}")
            if usb_id in registered:
                measurement.add(card)
    try:
        sources = read_accessory_mic_sources()
        accessory_status = "resolved"
    except (OSError, UnicodeError, ValueError) as exc:
        sources, accessory_status = (), "failed"
        log(f"event=aec_reconcile.accessory_mic status=failed error={exc}")
    return Observation(mic, channels, frozenset(measurement), sources, accessory_status)
