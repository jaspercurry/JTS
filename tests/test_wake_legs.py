# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Contract test for the wake-leg wire token (``jasper.playback_state.wake_legs``).

The ``on`` token and its port are baked into the historical telemetry
corpus, the fired_legs CSV and the bridge's emit port.
"""
from __future__ import annotations

import pytest

from jasper.playback_state import wake_legs


def test_on_leg_token_and_port_are_frozen():
    assert wake_legs.by_token("on") == wake_legs.LegSpec("on", 9876)


def test_lookup_raises_keyerror_on_miss():
    with pytest.raises(KeyError):
        wake_legs.by_token("raw0")
