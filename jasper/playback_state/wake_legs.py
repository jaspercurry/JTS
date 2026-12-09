# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Single source of truth for the wake-detection audio leg.

A *leg* is one named audio stream the AEC bridge emits over UDP and a
consumer subscribes to by port. The voice daemon builds one leg, ``on``;
``jasper.service_state.wake_ports`` reads its port from here.

Keep this file stdlib-only and import-cheap: the AEC bridge imports it.

Frozen-in-place contract: ``token`` is the on-the-wire / on-disk
identifier — the value in the ``wake_events.fired_legs`` CSV and the stem
of the ``wake_events`` per-leg columns — so a token is never renamed.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class LegSpec:
    """One named audio leg: its frozen wire token and localhost UDP port."""

    token: str
    udp_port: int


_BY_TOKEN = {leg.token: leg for leg in (LegSpec("on", 9876),)}


def by_token(token: str) -> LegSpec:
    """Look up a leg by its frozen wire / on-disk token. Raises ``KeyError``."""
    return _BY_TOKEN[token]
