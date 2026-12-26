# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""One owner for the room band edge (#1787). Which package may import which is ``[tool.importlinter]``'s."""

from __future__ import annotations

import inspect

from jasper.audio_measurement.charts.zero_db_band import REFERENCE_BAND_HZ
from jasper.audio_measurement.response import peq, room_boundary, snr_policy
from jasper.audio_measurement.response.band_ladders import SNR_BANDS_HZ


def test_the_room_band_edges_keep_their_values_and_order():
    edges = (room_boundary.GATED_SPEC_LOWER_EDGE_HZ, room_boundary.ROOM_BOUNDARY_MIN_HZ,
             room_boundary.ROOM_BOUNDARY_DEFAULT_HZ, room_boundary.ROOM_BOUNDARY_MAX_HZ)
    assert edges == (250.0, 250.0, 350.0, 500.0)


def test_each_reader_of_an_edge_takes_the_owner_s_value():
    assert REFERENCE_BAND_HZ[0] == room_boundary.GATED_SPEC_LOWER_EDGE_HZ
    assert inspect.signature(peq.design_peq).parameters["f_high"].default == room_boundary.ROOM_BOUNDARY_DEFAULT_HZ


def test_the_snr_band_tables_keep_an_edge_of_their_own():
    """350 Hz here is a fixed band edge. It does not follow the room boundary."""
    assert SNR_BANDS_HZ == (
        ("sub_bass", 20.0, 80.0), ("bass", 80.0, 160.0), ("upper_bass", 160.0, 350.0), ("transition", 350.0, 1000.0))
    assert snr_policy.CROSSOVER_SNR_BANDS_HZ[:4] == SNR_BANDS_HZ
