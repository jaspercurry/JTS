# SPDX-FileCopyrightText: 2026 Jasper Curry
# SPDX-License-Identifier: Apache-2.0

"""Saved timing verification policy: one verdict and the one action it asks for."""

from typing import Any, Iterable, Mapping

from jasper.audio_measurement.evidence_reasons import REASON_GRAPH_MISMATCH, REASON_SNR_SHORT
from jasper.platform.json_fields import finite_float

# 0.5 dB fallback: the predictor gives 0.0104 dB RMS for a 10 us error on an ideal 2.5 kHz LR4, so no room-independent floor can be derived.
TIMING_RESIDUAL_FLOOR_DB = 0.5
TIMING_COMPARABLE = "comparable"
TIMING_NOT_COMPARABLE = "not_comparable"
_MEASURE_TIMING = {"id": "measure_timing", "label": "measure timing again: louder, quieter room"}


def timing_verification(
    residual_rms_db: float | None, repeat_noise_db: float | None, *,
    snr_short: Iterable[str] = (), graph_mismatch: Iterable[str] = (),
) -> dict[str, Any]:
    """The saved pair's residual against today's sum; any reason makes it ``not_comparable`` (#5632)."""
    named = ((REASON_SNR_SHORT, sorted(set(snr_short))), (REASON_GRAPH_MISMATCH, sorted(set(graph_mismatch))))
    reasons = {code: values for code, values in named if values}
    return {"residual_rms_db": residual_rms_db, "repeat_noise_db": repeat_noise_db,
            "residual_floor_db": TIMING_RESIDUAL_FLOOR_DB,
            "status": TIMING_NOT_COMPARABLE if reasons else TIMING_COMPARABLE, "reasons": reasons}


def timing_next_action(
    timing: Mapping[str, Any], *, measured: bool = False, needs_measurement: bool = False,
    needs: Mapping[str, Any] | None = None,
) -> dict[str, str] | None:
    """A hint for the model, never a gate: what the round's timing asks for next. ``needs`` is the take's
    ``timing_needs``; when it carries the corner's numbers the fit band did not hold the corner (ADR-0464)."""
    verification = timing.get("verification") or {}
    residual, noise = (finite_float(verification.get(key)) for key in ("residual_rms_db", "repeat_noise_db"))
    if timing.get("saved") is not None:
        # See ADR-0345
        # Remove graph_mismatch, remeasure_timing and SummedAlignmentReference.unmodelled_targets once every
        # cardioid speaker has banked a speaker round after ADR-0345: only an older take can raise it.
        if REASON_GRAPH_MISMATCH in (verification.get("reasons") or {}):
            return {"id": "remeasure_timing", "label": "measure timing again: the take played a driver the check leaves out"}
        # A verdict stored before ADR-0345 has no status: its comparability is unknown, so it never resets.
        if verification and verification.get("status") != TIMING_COMPARABLE:
            return dict(_MEASURE_TIMING)
        if (residual is not None and noise is not None
                and residual > 3 * noise and residual > TIMING_RESIDUAL_FLOOR_DB):
            return {"id": "reset_timing", "label": "the saved timing no longer explains the sum: re-measure timing (reset timing)"}
    elif measured:
        return {"id": "apply_timing", "label": "timing measured; apply a document to save it"}
    elif needs_measurement:
        return timing_needs_hint(needs or {})
    return None


def timing_needs_hint(needs: Mapping[str, Any]) -> dict[str, str]:
    """What to measure when no timing fit ran: the corner, the overlap band and the trusted floor, in Hz."""
    fc, floor, band = needs.get("fc_hz"), needs.get("trusted_from_hz"), list(needs.get("overlap_band_hz") or ())
    if not needs:
        return dict(_MEASURE_TIMING)
    if fc is None or floor is None or len(band) != 2:
        return {"id": _MEASURE_TIMING["id"], "label": "measure timing: the round holds no summed take at the mark"}
    cause = (f"the captures are trusted only from {floor:.0f} Hz, above the corner {fc:.0f} Hz; more distance from "
             "the speaker and the microphone to the nearest surface lowers that floor" if floor >= fc else
             f"the trusted band does not hold the corner {fc:.0f} Hz")
    low, high = band
    return {"id": _MEASURE_TIMING["id"], "label": (
        f"measure timing again: no fit in the overlap band {low:.0f}-{high:.0f} Hz; {cause}")}
