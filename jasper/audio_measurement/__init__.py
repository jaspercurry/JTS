# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Shared acoustic-measurement kernel.

This package imports no feature layer: not :mod:`jasper.active_speaker`, not the
web flows. That is what lets every consumer read from it without a new
cross-package edge, and ``tests/test_audio_measurement_boundary_ssot.py`` pins it.
"""
