# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Single source of truth for wake-detection acoustic conditions.

A *condition* names the acoustic situation a wake event happens in
(``quiet`` / ``ambient`` / ``music``). The runtime ``ConditionContext``
estimator in the voice daemon *infers* it (music from the playback-reference
RMS the AEC bridge already computes; quiet vs ambient from a VAD-negative
noise-floor proxy), and the wake-event telemetry
(:mod:`jasper.service_state.wake_events` ``condition_class``) records it per
fire.

Stability contract — mirrors :mod:`jasper.playback_state.wake_legs`' frozen-token rule:

  * Recorded data stores the condition as a plain **string**, never an index
    into this tuple. Historical rows keep their label even if this set changes.
  * Consumers MUST tolerate a value outside the current set (older data or a
    forward-compat label).
  * **ADD** a condition freely — old data keeps its label and new data gets
    the new one. **RENAMING**
    a condition orphans historical data labelled with the old name; treat it
    like renaming a frozen ``wake_legs`` token — avoid it, or ship an alias.
"""
from __future__ import annotations

# Acoustic conditions, ordered quietest -> loudest interference. "ambient" is
# the realistic-home floor (AC, fridge, TV murmur; no music we control).
CONDITIONS: tuple[str, ...] = ("quiet", "ambient", "music")
