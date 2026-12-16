# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Generic Bluetooth control: adapter ops, scan, pair, connect.

The engine knows nothing about device classes; per-class behaviour lives in
``handlers/``. All BlueZ traffic happens in this package; the web layer is a
thin HTTP and SSE shell over it.
"""
