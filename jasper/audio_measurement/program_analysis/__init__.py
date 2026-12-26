# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Analysis of one recorded excitation program, from the program and the recording alone.

:func:`~jasper.audio_measurement.program_analysis.dispatch.analyze_program_capture`
is the entry. It finds each segment, checks its integrity, reads the clock
drift, the response of each driver, their alignment and the crossover
candidate. It does no I/O and holds no product policy: the product's crossover
transfers arrive as callables on
:class:`~jasper.audio_measurement.program_analysis.model.MeasurementPriors`.
"""
