# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""WiiM Remote 2 constants shared by the registry, adapter and bridge."""

# The registry profile, the adapter and the bridge's adapter table must name the
# same source, or the reconciler publishes one nobody produces.
WIIM_REMOTE_2_SOURCE_ID = "wiim_remote_2"

WIIM_REMOTE_2_MIC_UDP_PORT = 9892
WIIM_REMOTE_2_MIC_DEVICE = f"udp:{WIIM_REMOTE_2_MIC_UDP_PORT}"

# Bluetooth advertised-name pattern. The adapter and the registry must share it: a
# reconciler match that the adapter misses is a silent not_ready retry loop with no
# audio.
WIIM_REMOTE_2_NAME_RE = r"(?i)\bwiim remote 2\b"
