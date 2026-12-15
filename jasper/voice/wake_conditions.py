# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Single source of truth for wake acoustic conditions (quiet, ambient, music).

Stability contract, as for wake leg tokens: recorded data stores the plain
string, never an index; consumers tolerate an unknown value; add a condition
freely, but a rename orphans historical rows, so avoid it or ship an alias.
"""
from __future__ import annotations

# Acoustic conditions, ordered quietest -> loudest interference. "ambient" is
# the realistic-home floor (AC, fridge, TV murmur; no music we control).
CONDITIONS: tuple[str, ...] = ("quiet", "ambient", "music")
