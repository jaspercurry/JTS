# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Per-process registration of the canonical main_volume target and fader owner.

A process that swaps the CamillaDSP graph needs both;
`install_env_canonical_target_provider` gives it both.
"""
from __future__ import annotations

from jasper.camilla import client as camilla_client
from jasper.volume.volume_carrier import CamillaCarrier
from jasper.camilla.volume_owner import install_volume_owner


async def env_canonical_target_db() -> float:
    from jasper.volume.volume_coordinator import load_one_shot_coordinator  # lazy: import cost

    return await load_one_shot_coordinator(camilla_client.primary_controller()).get_camilla_target_db()


def install_env_canonical_target_provider() -> None:
    """Register this process's canonical main_volume target AND its fader owner.

    A swap's duck release lands at ``min(canonical, current + own depth)``;
    with no canonical target it falls back to the entry snapshot, which ignores
    a volume change made during the swap.

    jasper-voice does not call this: it registers the target reader and the
    owner of its own long-lived coordinator. Here the coordinator is built per
    call, because a release happens once per graph swap and a socket-activated
    wizard has to stay light.

    The owner is held, not per call: it carries the claim ledger, so a fresh
    one per call would arbitrate nothing. Its controller connects on first use.

    ``tests/camilla/test_canonical_target_registration.py`` pins which processes call
    this.
    """
    camilla_client.set_canonical_target_db_provider(env_canonical_target_db)
    install_volume_owner(CamillaCarrier(camilla=camilla_client.primary_controller()).volume_owner)
