# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Per-process registration of the canonical main_volume target and fader owner.

A process that swaps the CamillaDSP graph needs both;
`install_env_canonical_target_provider` gives it both.
"""
from __future__ import annotations

from jasper.volume.volume_carrier import CamillaCarrier
from jasper.camilla.volume_owner import install_volume_owner


async def env_canonical_target_db() -> float:
    from jasper.camilla.client import primary_controller  # lazy: test patch boundary (tests/test_volume_coordinator.py)
    from jasper.volume.volume_coordinator import load_one_shot_coordinator  # lazy: import cost, the actuator graph loads only when a swap releases its duck

    return await load_one_shot_coordinator(primary_controller()).get_camilla_target_db()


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

    ``tests/test_canonical_target_registration.py`` pins which processes call
    this.
    """
    from jasper.camilla.client import primary_controller, set_canonical_target_db_provider  # lazy: test patch boundary (tests/test_volume_coordinator.py)

    set_canonical_target_db_provider(env_canonical_target_db)
    install_volume_owner(CamillaCarrier(camilla=primary_controller()).volume_owner)
