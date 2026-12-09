# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from jasper.active_speaker.test_signal_plan import driver_sweep_duration_s


def test_driver_sweep_duration_is_longer_for_lf_and_bounded_for_tweeter() -> None:
    assert driver_sweep_duration_s("subwoofer") == 12.0
    assert driver_sweep_duration_s("woofer") == 12.0
    assert driver_sweep_duration_s("mid") == 8.0
    assert driver_sweep_duration_s("tweeter") == 4.0
    assert driver_sweep_duration_s("future_role") == 6.0
