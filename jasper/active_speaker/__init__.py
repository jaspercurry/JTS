# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The speaker tuning engine: declare the drivers, measure them, and apply a tune.

The packages follow the work, and a lower one never imports a higher one
(``[tool.importlinter]`` in ``pyproject.toml``):

- ``declaration``: what the owner says the speaker is, and the limits that sets.
- ``graph``: the CamillaDSP graph of a tune: written, read back and proved.
- ``plan``: which measurements a program needs.
- ``tune``: the candidate, and the applied tune.
- ``takes``: the recordings of a round, as saved records.
- ``capture``: play and record one stimulus under the measurement claims.
- ``crossover``, ``drivers``, ``bass``, ``rear``, ``room``: one layer of the tune each.
- ``diagnosis``: what a feature in a curve is, and the catalog of views.
- ``rounds``: a finished round: its evidence, its prescriptions and the next call.
- ``run``: one measurement run, from its preflight to its last take.

A daemon imports light modules such as ``state_paths`` from here, so this file
imports nothing (ADR-0226).
"""
