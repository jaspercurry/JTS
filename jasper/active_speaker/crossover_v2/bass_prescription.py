# SPDX-FileCopyrightText: 2026 Jasper Curry
# SPDX-License-Identifier: Apache-2.0

"""Admit a dynamic-bass descriptor, advise on its taste ranges (ADR-0461) and disclose the bands no bass
round qualified."""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from functools import partial
from typing import Any

from jasper.active_speaker.measurement_bass import BASS_BANDS_HZ
from jasper.audio_measurement.evidence_reasons import unavailable
from jasper.bass_extension.dynamic import (
    DYNAMIC_BASS_REFUSAL_REASONS, DynamicBassDescriptorError, dynamic_bass_gain_reserve_db,
    validate_dynamic_bass_descriptor,
)

from ._prescription_common import Advisory, advise, refuse

BASS_EVIDENCE_UNAVAILABLE = "bass_evidence_unavailable"
BASS_VALUE_OUT_OF_RANGE = "bass_value_out_of_range"
BASS_ADVISORY_CODES = frozenset({BASS_VALUE_OUT_OF_RANGE})
#: Each field's advised range ``(low, high, unit)``; ``None`` has no taste end. The descriptor refuses
#: only what the DSP cannot build or the reserve cannot price.
ADVISED_RANGES: dict[str, tuple[float | None, float | None, str]] = {
    "detector_lowpass_hz": (20.0, None, "Hz"),
    "compressor_threshold_dbfs": (-60.0, None, "dBFS"),
    "compressor_factor": (None, 20.0, "ratio"),
    "compressor_attack_s": (0.001, 0.1, "s"),
    "compressor_release_s": (0.01, 2.0, "s"),
    "source_hz": (20.0, None, "Hz"),
    "source_q": (0.3, None, "Q"),
    "target_q": (0.3, None, "Q"),
}

_advise = partial(advise, "bass")


def _bound(evidence: Mapping[str, Any]) -> Mapping[str, Any]:
    """Only evidence that names its round counts."""
    return evidence if evidence.get("round_id") else {}


def bass_evidence_summary(evidence: Mapping[str, Any]) -> dict[str, Any]:
    reason = evidence.get("code")
    detail = {"reason": reason} if reason is not None else {}
    if _bound(evidence).get("bass"):
        return {"status": "available", "detail": detail}
    return unavailable(BASS_EVIDENCE_UNAVAILABLE, detail)


@dataclass(frozen=True)
class BassPrescription:
    descriptor: Mapping[str, Any]
    round_id: str | None
    evidence: Mapping[str, Any]
    unqualified_boost_bands_hz: list[list[float]]
    answers_round: bool | None = None
    advisories: tuple[Advisory, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {**self.descriptor, "round_id": self.round_id, "answers_round": self.answers_round,
                **self.evidence, "unqualified_boost_bands_hz": self.unqualified_boost_bands_hz,
                "bass_reserve_db": dynamic_bass_gain_reserve_db(self.descriptor),
                "advisories": [advisory.to_dict() for advisory in self.advisories]}


def bass_prescription_response_format() -> dict[str, Any]:
    return {
        "optional_top_level": {
            "round_id": "evidence echo; a mismatch is disclosed as answers_round=false",
        },
        "refusal_reasons": sorted(DYNAMIC_BASS_REFUSAL_REASONS),
        "advisory_codes": sorted(BASS_ADVISORY_CODES),
    }


def _advisories(descriptor: Mapping[str, Any]) -> tuple[Advisory, ...]:
    values = {**descriptor, **descriptor["linkwitz_transform"]}
    advisories = []
    for name, (lo, hi, unit) in ADVISED_RANGES.items():
        value = values[name]
        if lo is not None and value < lo:
            advisories.append(_advise(BASS_VALUE_OUT_OF_RANGE, {"field": name}, value, lo, unit))
        if hi is not None and value > hi:
            advisories.append(_advise(BASS_VALUE_OUT_OF_RANGE, {"field": name}, value, hi, unit))
    return tuple(advisories)


def read_bass_prescription(raw: Any, *, evidence: Mapping[str, Any]) -> BassPrescription:
    try:
        descriptor = validate_dynamic_bass_descriptor({key: value for key, value in raw.items()
                                                       if key != "round_id"}
                                                      if isinstance(raw, Mapping) else raw)
    except DynamicBassDescriptorError as exc:
        refuse(exc.reason, str(exc), field=exc.field)
    bound = _bound(evidence)
    round_id = bound.get("round_id")
    lower = max(BASS_BANDS_HZ[0][0], descriptor["delta_highpass_hz"])
    upper = descriptor["detector_lowpass_hz"]
    bands = [(lo, hi) for lo, hi in BASS_BANDS_HZ if lo < upper and hi > lower]
    qualified = {tuple(band["band_hz"]) for view in bound.get("bass") or ()
                 for take in view.get("takes", []) for band in take.get("bands", [])
                 if band.get("fundamental_qualified") is True}
    # A detector corner at or below the first measured band's floor leaves that band as the endpoint.
    unqualified = [list(band) for band in bands or [BASS_BANDS_HZ[0]] if band not in qualified]
    echo = raw.get("round_id")
    return BassPrescription(descriptor, round_id, bass_evidence_summary(evidence), unqualified,
                            answers_round=None if echo is None else echo == round_id,
                            advisories=_advisories(descriptor))
