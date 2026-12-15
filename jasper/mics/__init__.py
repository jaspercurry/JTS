# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Per-mic-family profile modules (USB identity, card name, firmware, mixer).

One family exists today. Do not add a ``MicProfile`` interface or a registry
until a second family lands with its detection wiring; derive the interface
from the diff of the two profiles.
"""
from __future__ import annotations
