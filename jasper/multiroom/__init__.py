# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Multiroom speaker grouping ("bonds"): one leader, one or more followers.

Off by default: with grouping off no snapserver, snapclient or socket exists.
``jasper/control/handlers/grouping.py`` is the sole writer of ``grouping.env``.
Resolve config callables as ``config.load_config(...)`` at call time, never
by from-import, so a test monkeypatch reaches them (#1270, #1678).
"""
