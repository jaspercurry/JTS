# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Import-cheap wake capture UDP address.

Keep this file stdlib-only: the AEC bridge imports it.
"""
from __future__ import annotations

AEC_UDP_HOST = "127.0.0.1"
AEC_ON_PORT = 9876


def parse_udp_device(device: str) -> tuple[str, int] | None:
    """(host, port) for `udp://<host>:<port>` or `udp:<port>` (host 127.0.0.1); None for
    any other device, which takes the PortAudio path. Raises ValueError for a string
    that starts with `udp` but is malformed (typo guard).
    """
    if not device.lower().startswith("udp"):
        return None
    rest = device[3:]
    if rest.startswith("://"):
        rest = rest[3:]
        if ":" not in rest:
            raise ValueError(
                f"udp device {device!r} missing port (expected udp://HOST:PORT)"
            )
        host, port_str = rest.rsplit(":", 1)
    elif rest.startswith(":"):
        host = AEC_UDP_HOST
        port_str = rest[1:]
    else:
        raise ValueError(
            f"udp device {device!r} malformed; "
            f"use 'udp:PORT' or 'udp://HOST:PORT'"
        )
    try:
        port = int(port_str)
    except ValueError as e:
        raise ValueError(
            f"udp device {device!r} has non-integer port {port_str!r}"
        ) from e
    if not (1 <= port <= 65535):
        raise ValueError(f"udp device {device!r} port {port} out of range")
    return host, port
