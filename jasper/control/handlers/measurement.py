# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""HTTP routes for the measurement hold.

Acquire doubles as renew for the incumbent, so the owner's refresh loop
re-issues one command. TTL, expiry and owner scoping live in
``jasper.measurement_window.hold``.
"""

from __future__ import annotations

from typing import Callable

from jasper.measurement_window import hold as measurement_hold
from jasper.platform.http_json import JsonAnswer, Refused
from ._base import ControlHandlerMixin


class MeasurementRoutes(ControlHandlerMixin):
    def _get_measurement(self) -> JsonAnswer:
        # What /state.measurement carries, on its own cheap route: preflight
        # reads it before measuring, and /state has a 20 s budget. Ungated: it
        # reveals only what /state already does.
        return {"measurement": measurement_hold.snapshot()}

    def _post_measurement_hold(self) -> JsonAnswer:
        # Body: {"owner": "<name>"}. A DIFFERENT owner gets 409 naming the
        # incumbent: this is the cross-process mutex.
        return self._change_hold(measurement_hold.acquire)

    def _post_measurement_release(self) -> JsonAnswer:
        # Body: {"owner": "<name>"}. Releasing a hold somebody else owns is a
        # 409, never a silent un-gate of their live capture.
        return self._change_hold(measurement_hold.release)

    def _change_hold(self, change: Callable[[str], dict]) -> JsonAnswer:
        owner = str(self._read_json().get("owner") or "").strip()
        if not owner:
            raise Refused("missing owner")
        try:
            return {"measurement": change(owner)}
        except measurement_hold.MeasurementHoldConflict as e:
            raise Refused(
                str(e), 409, owner=e.owner, measurement=measurement_hold.snapshot(),
            ) from e
