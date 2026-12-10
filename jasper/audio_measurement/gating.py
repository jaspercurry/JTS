# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Impulse-response gating and the low-frequency validity floor.

A domestic room contaminates a far-field capture with a floor/wall/ceiling reflection a few
milliseconds after the direct sound, so any quantity derived from the deconvolved impulse
response is trustworthy only above ``f_valid ~= 1 / window_seconds`` — see
docs/active-crossover-information-design.md "Measurement validity: gating and the low-frequency
floor".

Pipeline stage: **derive**. No I/O, no state. The gate window ends at :func:`search_bound_ms`
after the direct peak: the declared room's first bounce at the capture's distance, or
:data:`SEARCH_T_MAX_MS` with no room declared. JTS never searches the impulse for the
reflection; the declared geometry is the bound.

``scipy`` is imported lazily inside :func:`analytic_signal`, so the socket-activated
``/sound/`` wizard stays light until a measurement runs.
"""

from __future__ import annotations

import logging
import math
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import numpy as np

logger = logging.getLogger(__name__)

WINDOW_KIND = "half_hann_tail"

# Search bound after the direct peak, in ms, where no room is declared: covers domestic floor
# bounces (~4-5 ms). A declared room's first bounce replaces it (#3665 item 10).
SEARCH_T_MAX_MS = 7.0
# Fraction of the reflection-free span given to the half-Hann tail taper.
TAPER_FRACTION = 0.25
# Pre-peak lead of a forced-span window. Zero lead splits the direct arrival's main lobe
# and truncates its low-frequency pre-ringing, so a sub-500 Hz feature reads many dB too
# deep (P1).
PHASE_GATE_LEAD_MS = 1.0

# Stricter floor DISCLOSED beside the nominal 1/T one (~2.5/T is where a gated magnitude is
# actually trustworthy; on jts3 the 1-4 kHz crossover-band magnitude MOVED 2.1 dB across
# 3/5/7/10 ms gates below this floor, holding to <=0.006 dB above it,
# captures/gating-experiments-20260731 §4).
#
# SIZES NO WINDOW, and no refusal rule reads it. It bounds one verdict (#2551): the flat spec's
# band clamps grade above it.
TRUSTED_FLOOR_MULTIPLIER = 2.5


FLOOR_SEARCH_BOUND = "search_span_bound"
# Entanglement-floor provenance (:func:`f_entanglement_floor_hz`), the vocabulary's single home
# (#3502). Unknown is NEVER read as clean: nothing was proven.
ENTANGLEMENT_SOURCE_DECLARED = "declared_geometry"
ENTANGLEMENT_SOURCE_UNKNOWN = "unknown"
#: The closed set of provenance words. A value outside it is a caller bug,
#: not data: the field is a vocabulary, not free text.
ENTANGLEMENT_SOURCES = frozenset({ENTANGLEMENT_SOURCE_DECLARED, ENTANGLEMENT_SOURCE_UNKNOWN})
#: Where a gate's search bound came from: the declared room's first bounce at the
#: capture's distance, or :data:`SEARCH_T_MAX_MS` with no room declared.
SEARCH_BOUND_DECLARED = ENTANGLEMENT_SOURCE_DECLARED
SEARCH_BOUND_DEFAULT = "search_default"
NEAR_FIELD_EXEMPT = "near_field"


def f_valid_floor_hz(window_s: float) -> float:
    """``f_valid ~= 1 / window_s`` — a 4 ms window resolves nothing below 250 Hz. A
    non-positive/non-finite window returns ``+inf`` (no frequency clears the floor)."""
    if not (window_s > 0) or not math.isfinite(window_s):
        return float("inf")
    return 1.0 / window_s


def f_trusted_floor_hz(window_s: float) -> float:
    """``f_trusted ~= 2.5 / window_s``, disclosed beside :func:`f_valid_floor_hz`. Nothing in
    the gate or refusal rules reads this; the flat spec's band clamps do (see
    :data:`TRUSTED_FLOOR_MULTIPLIER`)."""
    return TRUSTED_FLOOR_MULTIPLIER * f_valid_floor_hz(window_s)


def f_entanglement_floor_hz(t_first_bounce_s: float) -> float:
    """``2.5 / t_first_bounce`` — the room's own floor. Below it, a window long enough to
    resolve the frequency already contains the reflection, so no gate length separates
    speaker from room."""
    if not math.isfinite(t_first_bounce_s) or not (t_first_bounce_s > 0):
        raise ValueError(
            f"t_first_bounce_s must be finite and positive (got {t_first_bounce_s!r})"
        )
    return TRUSTED_FLOOR_MULTIPLIER / t_first_bounce_s


def intersect_bands(a: tuple[float, float], b: tuple[float, float]) -> tuple[float, float] | None:
    """Strict ``lo < hi``: a zero-width touch, and any non-finite edge, is ``None``."""
    lo, hi = max(a[0], b[0]), min(a[1], b[1])
    return (lo, hi) if lo < hi else None


@dataclass(frozen=True)
class EntanglementFloor:
    """The invariant lives HERE: a floor is known exactly when its source is not
    :data:`ENTANGLEMENT_SOURCE_UNKNOWN`, enforced at construction."""

    hz: float | None
    source: str

    def __post_init__(self) -> None:
        if not isinstance(self.source, str) or self.source not in ENTANGLEMENT_SOURCES:
            raise ValueError(
                f"source must be one of {sorted(ENTANGLEMENT_SOURCES)} "
                f"(got {self.source!r})"
            )
        if (self.hz is None) != (self.source == ENTANGLEMENT_SOURCE_UNKNOWN):
            raise ValueError(
                f"floor and source disagree (got {self.hz!r} and {self.source!r}): "
                "a known floor names where it came from, and an unknown one "
                "carries no number"
            )
        if self.hz is not None:
            if isinstance(self.hz, bool):
                raise TypeError(f"floor must be a frequency, not a bool (got {self.hz!r})")
            object.__setattr__(self, "hz", float(self.hz))
        if self.hz is not None and not (math.isfinite(self.hz) and self.hz > 0.0):
            raise ValueError(f"floor must be finite and positive (got {self.hz!r})")


def analytic_signal(x: np.ndarray) -> np.ndarray:
    """scipy's Hilbert transform. The module's only ``scipy`` import site, kept out of module
    scope for the socket-activated wizard. :func:`analytic_envelope` is this function's
    magnitude; a caller that also needs the PHASE uses this one."""
    import numpy as np  # lazy: import cost
    from scipy.signal import hilbert

    return hilbert(np.asarray(x, dtype=np.float64))


def analytic_envelope(x: np.ndarray) -> np.ndarray:
    """Analytic-signal magnitude envelope (the ETC magnitude) of ``x``."""
    import numpy as np  # lazy: import cost

    return np.abs(analytic_signal(x))


def _idx_to_ms(idx: int, sample_rate: float) -> float:
    """Sample index to milliseconds; guards the divide for a degenerate rate."""
    if sample_rate <= 0 or not math.isfinite(sample_rate):
        return 0.0
    return 1000.0 * idx / sample_rate





def _fragment(
    *,
    direct_peak_ms: float,
    window_ms: float | None,
    floor_hz: float | None,
    trusted_floor_hz: float | None,
    floor_source: str | None,
    bound_ms: float | None = None,
    bound_source: str | None = None,
) -> dict[str, Any]:
    """THE single writer of a gating block's shape (everything but ``applied``/
    ``exempt_reason``, which the caller supplies). ``direct_peak_ms`` is from the analysed IR's
    start; ``search_bound_ms`` is from the direct peak."""
    return {
        "direct_peak_ms": direct_peak_ms,
        "window_ms": window_ms,
        "window": WINDOW_KIND,
        "f_valid_floor_hz": floor_hz,
        "f_trusted_hz": trusted_floor_hz,
        "floor_source": floor_source,
        "search_bound_ms": bound_ms,
        "search_bound_source": bound_source,
    }


def build_gate_window(
    n: int,
    *,
    peak_idx: int,
    span: int,
    taper_fraction: float = TAPER_FRACTION,
    lead: int | None = None,
) -> np.ndarray:
    """Unity from the head through ``peak_idx``, a flat plateau, then a half-Hann tail
    ``0.5 * (1 + cos(pi t))`` over the last ``taper_fraction`` of ``span`` samples, zero past
    ``peak_idx + span``. The single owner of that shape.

    ``lead=None`` is the shipped path: rectangular to index 0. An integer starts the window
    ``lead`` samples before the peak with a raised-cosine fade, for a FORCED span (an unbounded
    head would make the fade edge itself a spectral feature). Raises ``ValueError`` when the
    window would not fit inside ``n`` rather than silently truncating.
    """
    import numpy as np  # lazy: import cost

    end = peak_idx + span
    if span <= 0 or peak_idx < 0 or end >= n:
        raise ValueError(
            f"gate window does not fit: n={n} peak_idx={peak_idx} span={span}"
        )
    win = np.zeros(n, dtype=np.float64)
    if lead is None:
        win[: peak_idx + 1] = 1.0
    else:
        start = max(0, peak_idx - lead)
        win[start : peak_idx + 1] = 1.0
        fade = peak_idx - start
        if fade:
            win[start:peak_idx] = np.hanning(fade * 2)[:fade]
    taper_len = max(1, int(round(taper_fraction * span)))
    flat_end = max(peak_idx, end - taper_len)
    win[peak_idx:flat_end] = 1.0
    tail_len = end - flat_end  # always > 0: taper_len >= 1 and span > 0
    idx = np.arange(flat_end, end + 1)
    t = (idx - flat_end) / tail_len
    win[flat_end : end + 1] = 0.5 * (1.0 + np.cos(np.pi * t))
    # win[end + 1:] stays 0 from initialization.
    return win


def gated_segment(
    ir: np.ndarray,
    sample_rate: int,
    *,
    gate_ms: float,
    peak_idx: int,
    lead_ms: float = PHASE_GATE_LEAD_MS,
) -> tuple[np.ndarray, int]:
    """``ir`` through :func:`build_gate_window` at a forced ``gate_ms`` span, led by
    ``lead_ms``. Returns ``(segment, lead)``: the segment starts ``lead`` samples
    before ``peak_idx``."""
    import numpy as np  # lazy: import cost

    span = int(round(gate_ms * 1e-3 * sample_rate))
    lead = int(round(lead_ms * 1e-3 * sample_rate))
    start = max(0, peak_idx - lead)
    lead = peak_idx - start
    want = lead + span + 1
    segment = np.asarray(ir[start : start + want], dtype=np.float64)
    if segment.size < want:
        segment = np.pad(segment, (0, want - segment.size))
    window = build_gate_window(
        want, peak_idx=lead, span=span, taper_fraction=TAPER_FRACTION, lead=lead
    )
    return segment * window, lead


def search_bound_ms(declared_first_bounce_s: float | None) -> float:
    """Where the gate window ends after the direct peak: the declared room's first bounce
    at the capture's distance, or :data:`SEARCH_T_MAX_MS` with no room declared."""
    return SEARCH_T_MAX_MS if declared_first_bounce_s is None else 1000.0 * float(declared_first_bounce_s)



def gate_impulse_response(
    ir: np.ndarray,
    sample_rate: int,
    *,
    direct_peak_idx: int | None = None,
    taper_fraction: float = TAPER_FRACTION,
    declared_first_bounce_s: float | None = None,
) -> tuple[np.ndarray, dict[str, Any]]:
    """Returns ``(gated_ir, fragment)``. ``gated_ir`` is the SAME length as ``ir``: 1.0 through
    the direct peak, a flat plateau, a half-Hann taper into :func:`search_bound_ms` of
    ``declared_first_bounce_s`` (or the IR's end, if sooner), then 0. ``fragment`` is the block
    MINUS ``applied``/``exempt_reason`` (caller derives: ``applied = fragment["floor_source"] is
    not None``).

    ``direct_peak_idx`` defaults to ``argmax(|ir|)``. A silent/NaN IR, a degenerate rate, or no
    span after the peak is returned unchanged, with every fragment field except
    ``direct_peak_ms`` ``None``.
    """
    import numpy as np  # lazy: import cost

    ir_arr = np.asarray(ir)
    n = ir_arr.shape[0] if ir_arr.ndim == 1 else 0
    ab = np.abs(np.asarray(ir_arr, dtype=np.float64))
    sr = float(sample_rate)
    t_max_ms = search_bound_ms(declared_first_bounce_s)

    p = 0
    if ab.size:
        p = int(direct_peak_idx) if direct_peak_idx is not None else int(np.argmax(ab))
        p = int(np.clip(p, 0, ab.size - 1))
    peak = float(np.max(ab)) if ab.size else 0.0
    rate_ok = sr > 0 and math.isfinite(sr)
    end = min(n - 1, p + int(round(t_max_ms * 1e-3 * sr))) if rate_ok else p
    span = end - p
    if not rate_ok or not math.isfinite(peak) or peak <= 0 or span <= 0:
        logger.debug("gating: ungateable IR (n=%d direct_peak_idx=%d); leaving ungated", n, p)
        return np.asarray(ir_arr, dtype=np.float32), _fragment(
            direct_peak_ms=_idx_to_ms(p, sr),
            window_ms=None,
            floor_hz=None,
            trusted_floor_hz=None,
            floor_source=None,
        )

    win = build_gate_window(n, peak_idx=p, span=span, taper_fraction=taper_fraction)
    gated = (ir_arr.astype(np.float64) * win).astype(np.float32)
    return gated, _fragment(
        direct_peak_ms=_idx_to_ms(p, sr),
        window_ms=1000.0 * span / sr,
        floor_hz=f_valid_floor_hz(span / sr),
        trusted_floor_hz=f_trusted_floor_hz(span / sr),
        floor_source=FLOOR_SEARCH_BOUND,
        bound_ms=t_max_ms,
        bound_source=SEARCH_BOUND_DEFAULT if declared_first_bounce_s is None else SEARCH_BOUND_DECLARED,
    )


def exempt_gating_block(
    ir: np.ndarray,
    sample_rate: int,
    *,
    reason: str = NEAR_FIELD_EXEMPT,
) -> dict[str, Any]:
    """A near-field capture is too close for a room reflection to contaminate it, so it is
    never gated. ``direct_peak_ms`` is still recorded so a gating block is persisted whenever
    an IR exists."""
    import numpy as np  # lazy: import cost

    ir_arr = np.asarray(ir)
    n = ir_arr.shape[0] if ir_arr.ndim == 1 else 0
    peak_idx = int(np.argmax(np.abs(ir_arr))) if n else 0
    return {
        "applied": False,
        "exempt_reason": reason,
        **_fragment(
            direct_peak_ms=_idx_to_ms(peak_idx, float(sample_rate)),
            window_ms=None,
            floor_hz=None,
            trusted_floor_hz=None,
            floor_source=None,
        ),
    }
