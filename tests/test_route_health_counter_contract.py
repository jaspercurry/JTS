# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Cross-language pins for the route-health counters a measurement take reads."""
from __future__ import annotations

from jasper.platform.route_health import (
    TAKE_FAULT_COUNTER_PATHS,
    TAKE_FAULT_COUNTER_SUFFIXES,
)

from ._status_contract import contract_at, status_contract


def test_take_fault_counters_are_numbers_in_the_status_contracts():
    assert not {"xrun_count", "xrun_rate_per_hour", "last_xrun_age_ms"} & status_contract("outputd")["content"].keys()
    for surface, *path in (*TAKE_FAULT_COUNTER_PATHS, *TAKE_FAULT_COUNTER_SUFFIXES):
        kinds = contract_at(surface, tuple(path))
        assert isinstance(kinds, str) and "number" in kinds.split("|"), (surface, path, kinds)
