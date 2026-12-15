# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Concern-scoped route mixins for :mod:`jasper.control.server`.

The server module retains request guards, route tables, and dispatch ordering.
These mixins own the route bodies behind that stable boundary — grouping,
system, and peering also own module-level singletons, and peering owns its
daemon's lifecycle.
"""
