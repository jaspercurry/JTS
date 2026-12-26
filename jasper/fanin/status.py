# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Pi-side field contracts for jasper-fanin's ``STATUS`` JSON, kept once for
every reader. Import-light for the socket-activated wizard."""
from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

from jasper.platform.status_socket import FANIN_STATUS_SOCKET, read_status_socket_or_none

if TYPE_CHECKING:
    from jasper.platform.status_types import FaninInput, FaninStatus


# The input lanes' ``source`` vocabulary is rust/jasper-fanin/src/mixer.rs
# ``LaneTransport``: ``lane`` (an snd-aloop capture substream), ``direct`` (the USB
# gadget capture, which fan-in owns directly) and ``disabled`` (a roster lane
# with no transport).
FANIN_INPUT_SOURCE_DIRECT = "direct"
USBSINK_INPUT_LABEL = "usbsink"

# ``direct.health`` tokens produced by rust/jasper-fanin: an instantaneous signal
# owned by the capture process. The cumulative reopen counters describe
# successful self-heal activity and are deliberately not read here as permission
# to add or remove the USB function.
DIRECT_HEALTH_CAPTURING = "capturing"
DIRECT_HEALTH_IDLE = "idle"
DIRECT_HEALTH_BROKEN = "broken"


@dataclass(frozen=True)
class DirectHealthSample:
    """The identity-bound USB DIRECT lane's status projection.

    A climb in ``reopens`` or ``card_gen_reopens`` means fan-in closed and
    reopened a capture handle, not that the recovery failed; readiness is
    ``present`` plus ``health``.
    """

    present: bool
    health: str
    reopens: int
    card_gen_reopens: int
    frames_read: int


def _as_int(raw: Any) -> int:
    try:
        return int(raw)
    except (TypeError, ValueError):
        return 0


def extract_direct_sample(
    fanin_status: FaninStatus | None,
) -> DirectHealthSample | None:
    """Return the USB DIRECT lane's health projection, or ``None``.

    Bound to both ``label=usbsink`` and ``source=direct`` so an ordinary ALoop
    lane or a future direct lane cannot be mistaken for this one.
    """

    entry = fanin_usbsink_input(fanin_status)
    if not entry or entry.get("source") != FANIN_INPUT_SOURCE_DIRECT:
        return None
    direct = entry.get("direct")
    if not isinstance(direct, dict):
        return None
    return DirectHealthSample(
        present=bool(direct.get("present", False)),
        health=str(direct.get("health", "")),
        reopens=_as_int(direct.get("reopens")),
        card_gen_reopens=_as_int(direct.get("card_gen_reopens")),
        frames_read=_as_int(entry.get("frames_read")),
    )


def read_fanin_status(
    socket_path: str = FANIN_STATUS_SOCKET,
    *,
    timeout_sec: float = 1.0,
    max_bytes: int = 64 * 1024,
) -> FaninStatus | None:
    if timeout_sec <= 0 or max_bytes <= 0:
        return None
    return cast("FaninStatus | None", read_status_socket_or_none(
        socket_path,
        timeout=timeout_sec,
        max_bytes=max_bytes,
    ))


def fanin_inputs_by_label(
    fanin_status: FaninStatus | None,
) -> dict[str, FaninInput]:
    """Project a raw fan-in STATUS's ``inputs`` list into ``{label: lane}``.

    Fail-soft: whatever is missing or malformed drops out rather than raising.

    Takes the raw STATUS only. Health snapshots that republish lanes key them
    by SOURCE ID, not by fan-in label (``bluealsa`` is the ``bluetooth``
    source's lane), so passing one here would silently miss lanes.
    """

    if not isinstance(fanin_status, dict):
        return {}
    inputs = fanin_status.get("inputs")
    if not isinstance(inputs, list):
        return {}
    return {
        entry["label"]: entry
        for entry in inputs
        if isinstance(entry, dict) and isinstance(entry.get("label"), str)
    }


def fanin_usbsink_input(
    fanin_status: FaninStatus | None,
) -> FaninInput | None:
    """fan-in's USB input entry, bound to its label: input order is not stable,
    and other lanes may also use ``source=direct`` in future."""

    return fanin_inputs_by_label(fanin_status).get(USBSINK_INPUT_LABEL)


def fanin_usbsink_lane_is_direct(fanin_status: FaninStatus | None) -> bool:
    """True when fan-in DIRECT-captures the UAC2 gadget: that lane is then the
    sole live USB ingress. A missing or malformed STATUS answers ``False``."""

    entry = fanin_usbsink_input(fanin_status)
    return bool(entry and entry.get("source") == FANIN_INPUT_SOURCE_DIRECT)


__all__ = [
    "DIRECT_HEALTH_BROKEN",
    "DIRECT_HEALTH_CAPTURING",
    "DIRECT_HEALTH_IDLE",
    "FANIN_INPUT_SOURCE_DIRECT",
    "USBSINK_INPUT_LABEL",
    "extract_direct_sample",
    "fanin_inputs_by_label",
    "fanin_usbsink_input",
    "fanin_usbsink_lane_is_direct",
    "FANIN_STATUS_SOCKET",
    "read_fanin_status",
]
