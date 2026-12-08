# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the wake-condition taxonomy single source of truth."""
from __future__ import annotations

from jasper.playback_state.wake_conditions import CONDITIONS


def test_conditions_taxonomy():
    # Stored wake_events rows carry these labels (see the module's
    # stability contract), so a change should fail loudly here.
    assert CONDITIONS == ("quiet", "ambient", "music")
