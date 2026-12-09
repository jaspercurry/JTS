# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Guard for the USB audio-level threshold — now DISPLAY-ONLY.
"""
from __future__ import annotations

from jasper import mux
from jasper.playback_state import source_state
from jasper.control import state_aggregate


def test_usbsink_playing_rms_dbfs_value():
    """Pin the display threshold so a change to it is deliberate, not accidental."""
    assert source_state.USBSINK_PLAYING_RMS_DBFS == -60.0


def test_state_aggregate_is_the_display_consumer():
    """The threshold's only remaining job is the /state level readout, via
    `usbsink_direct_audible`. Pin that the display module still imports it so the
    'display-only' rationale above stays true."""
    assert hasattr(state_aggregate, "usbsink_direct_audible")
    assert (
        state_aggregate.usbsink_direct_audible
        is source_state.usbsink_direct_audible
    )


def test_mux_no_longer_gates_arbitration_on_level():
    """The arbiter must not reference the audio-level threshold at all — the
    source-neutral policy operates on confirmed frame-flow transitions."""
    assert not hasattr(mux, "USBSINK_PLAYING_RMS_DBFS")
    assert not hasattr(mux, "usbsink_direct_rms_dbfs")
