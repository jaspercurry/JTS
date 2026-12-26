# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Multiroom speaker grouping ("bonds"): one leader, one or more followers.

Off by default: with grouping off no snapserver, snapclient or socket exists.
``jasper/control/handlers/grouping.py`` writes the bond to ``grouping.env``;
``jasper/web/rooms_setup.py`` saves only a moved ``peer_addr`` there. Each is a
read-modify-write under the lock of that file.
"""
