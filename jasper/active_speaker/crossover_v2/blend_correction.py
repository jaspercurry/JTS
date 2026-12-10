"""The blend correction's shared bounds.

A blend correction is RBJ Peaking CUTS (more than :data:`BLEND_MAX_FILTERS` is advised),
emitted PRE-SPLIT on the stereo bus (``camilla_yaml.pipeline._emit_baseline_pipeline``):
one ``B(f)`` on every role scales the sum and leaves the inter-driver complex
ratio untouched, so the correction is common-mode by construction. Canonical
contract: ``docs/active-speaker-tuning-layers-design.md``, decision 10.
"""

from __future__ import annotations

__all__ = [
    "BLEND_FILTER_Q",
    "BLEND_MAX_FILTERS",
    "BLEND_MAX_FILTER_CUT_DB",
    "BLEND_MIN_CUT_DB",
]


#: How many Peaking cuts one blend correction should carry (an advisory, ADR-0461). Two, because the
#: evidence does not support fine sculpting: one mono sweep per position, an
#: honesty mask that removes bins inside the very window being corrected, and
#: a null detector that is uncalibrated in this band.
BLEND_MAX_FILTERS = 2

#: Q of a blend cut. A deliberate tightening against the fit engine's own
#: ``Q <= 8`` peaking ceiling; 2.0 is the Q every series-1 peaking filter
#: actually used, so the loop has already realized the shape on hardware. A cut
#: wider than its defect over-corrects the shoulders (the skirt damage that
#: rolled back both prescribed rounds).
BLEND_FILTER_Q = 2.0

#: Per-filter cut ceiling, dB: a deterministic solver's emission bound and
#: nothing else's (a PRESCRIBED cut has no depth ceiling, ADR-0207). Derived:
#: the woofer's ``measured_excess_db`` inside the blind zone was 2.09-2.26 dB
#: across series-1 rounds (1291.4-2077.2 Hz) and this model's measured tracking
#: error on jts3 is 0.5 dB, so 2.26 + 0.5 = 2.76, rounded to 3.0.
BLEND_MAX_FILTER_CUT_DB = 3.0

#: The smallest cut worth emitting, dB — this model's own measured tracking
#: error. A correction smaller than the gap between what the model predicts and
#: what the hardware realizes cannot be honestly claimed.
BLEND_MIN_CUT_DB = 0.5
