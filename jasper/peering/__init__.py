# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Multi-device wake-word arbitration ("peering"): one speaker answers a wake.

Off by default: a solo speaker opens no multicast socket and advertises
nothing. Multicast uses TTL 1, so arbitration never leaves the subnet. Keep
this package's import light; the daemon, UDS and Avahi modules are imported
from their submodules. See ADR-0127 and ADR-0246.
"""
