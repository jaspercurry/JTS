# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from typing import Any, Mapping, Sequence

from jasper.active_speaker.declaration.crossover_section import CrossoverSection
from jasper.active_speaker.declaration.preset import (
    ActiveSpeakerConfigError, ActiveSpeakerPreset, CrossoverRegion, lowest_driver_role, required_driver_roles,
)
from jasper.active_speaker.graph.emit.devices import _finite_float
from jasper.active_speaker.graph.emit.ledger import MAX_PROGRAM_HEADROOM_DB, _correction_bool, _correction_value
from jasper.active_speaker.graph.emit.topology import _ordered_regions, _output_count
from jasper.active_speaker.graph.names import (
    bass_management_hp_name, blend_correction_name, driver_baseline_gain_name, driver_baseline_limiter_name,
    driver_delay_name, driver_limiter_name, driver_linearization_peak_name, driver_linearization_shelf_name,
    driver_linearization_taper_name, name_token, output_commission_mute_name, program_protection_name, room_peq_name,
    sub_baseline_gain_name, sub_baseline_limiter_name, sub_lowpass_name,
)
from jasper.camilla.config_contract import DEFAULT_SAMPLE_RATE
from jasper.camilla.emit import emit_delay_filter, emit_gain_filter, emit_linkwitz_riley, emit_peaking_biquad, fmt
from jasper.camilla.stereo_prefix import emit_filter_spec
from jasper.output.speaker_layout import SUB_CROSSOVER_ORDER
from jasper.platform.biquad import SHELF_BIQUAD_TYPES, FilterSpec, PeqFilter

STARTUP_LIMITER_CLIP_LIMIT_DB = -12.0

BASELINE_LIMITER_CLIP_LIMIT_DB = -1.0

PROGRAM_HEADROOM_EXHAUSTED = "program_headroom_exhausted"
PROGRAM_HEADROOM_BINDING = "program_headroom"


class ProgramHeadroomExhausted(ActiveSpeakerConfigError):
    code = PROGRAM_HEADROOM_EXHAUSTED

    def __init__(self, charge_db: float) -> None:
        super().__init__(f"program headroom {charge_db:g} dB exceeds {MAX_PROGRAM_HEADROOM_DB:g} dB")
        self.charge_db = charge_db
        self.evidence = {"value": charge_db, "limit": MAX_PROGRAM_HEADROOM_DB, "unit": "dB",
                         "binding": PROGRAM_HEADROOM_BINDING}


def _emit_limiter_filter(name: str, *, clip_limit_db: float) -> list[str]:
    # ``soft_clip: true`` bends every sample, not only peaks. See ADR-0502.
    return [
        f"  {name}:",
        "    type: Limiter",
        "    parameters:",
        "      soft_clip: false",
        f"      clip_limit: {fmt(clip_limit_db)}",
    ]


def _crossover_filter_name(
    role: str,
    region: CrossoverRegion,
    *,
    highpass: bool,
) -> str:
    suffix = "hp" if highpass else "lp"
    return f"as_{name_token(role)}_{name_token(region.id)}_{suffix}"


def _validated_driver_corrections(
    preset: ActiveSpeakerPreset,
    corrections: dict[str, dict[str, float | bool]] | None,
) -> dict[str, dict[str, float | bool]]:
    safe_corrections: dict[str, dict[str, float | bool]] = {}
    for role, values in (corrections or {}).items():
        if role not in required_driver_roles(preset.way_count):
            continue
        if not isinstance(values, dict):
            continue
        gain_db = _correction_value({role: values}, role, "gain_db", 0.0)
        delay_ms = _correction_value({role: values}, role, "delay_ms", 0.0)
        if gain_db > 0:
            raise ActiveSpeakerConfigError(
                f"baseline correction gain for {role} must not be positive"
            )
        if delay_ms < 0 or delay_ms > 20:
            raise ActiveSpeakerConfigError(
                f"baseline delay for {role} must be between 0 and 20 ms"
            )
        safe_corrections[role] = {
            "gain_db": gain_db,
            "delay_ms": delay_ms,
            "inverted": bool(values.get("inverted")),
        }
    return safe_corrections


# The reduced shape only, {role: [{biquad_type, freq, q, gain}, ...]}: a full LinearizationFit.to_dict() is candidate
# evidence, not emitter input.

LINEARIZATION_BIQUAD_TYPES = frozenset({"Peaking", "Highshelf", "Lowshelf"})


def linearization_slot(
    index: int, count: int, filters: Sequence[Mapping[str, Any]],
) -> str:
    """One filter's role in a linearization chain by POSITION: ``"shelf"`` (a leading Highshelf/Lowshelf), ``"taper"``
    (a trailing Highshelf after a Lowshelf lead), else ``"peak"``. It classifies whatever order the input carries;
    ``_validate_linearization_shelf_structure`` enforces the order.
    """
    biquad_type = filters[index]["biquad_type"]
    leading_is_lowshelf = count > 0 and filters[0]["biquad_type"] == "Lowshelf"
    if index == 0 and biquad_type in SHELF_BIQUAD_TYPES:
        return "shelf"
    if (
        index == count - 1
        and index != 0
        and biquad_type == "Highshelf"
        and leading_is_lowshelf
    ):
        return "taper"
    return "peak"


def _validated_biquad_entry(
    entry: Any,
    *,
    label: str,
    allowed_types: frozenset[str],
    max_gain_db: float | None,
    sample_rate: int = DEFAULT_SAMPLE_RATE,
) -> dict[str, Any]:
    """Re-validate ONE persisted biquad record, or raise.

    The list crossed a JSON round trip, so no value is trusted, and an out-of-range one RAISES rather than clamps: it
    means the record was not written by the code that claims to own it. Types, gain ceiling, count and order are each
    caller's policy. CamillaDSP refuses a biquad at or above Nyquist at ``--check``.
    """

    if not isinstance(entry, Mapping):
        raise ActiveSpeakerConfigError(f"{label} filter must be a mapping")
    biquad_type = entry.get("biquad_type")
    if biquad_type not in allowed_types:
        raise ActiveSpeakerConfigError(
            f"{label} biquad_type must be one of "
            f"{sorted(allowed_types)}, not {biquad_type!r}"
        )
    freq = _finite_float(entry.get("freq"), f"{label} freq")
    q = _finite_float(entry.get("q"), f"{label} q")
    gain = _finite_float(entry.get("gain"), f"{label} gain")
    if freq <= 0:
        raise ActiveSpeakerConfigError(f"{label} freq must be positive")
    nyquist_hz = sample_rate / 2.0
    if freq >= nyquist_hz:
        raise ActiveSpeakerConfigError(
            f"{label} freq must be below Nyquist ({nyquist_hz} Hz at "
            f"{sample_rate} Hz sample rate)"
        )
    if q <= 0:
        raise ActiveSpeakerConfigError(f"{label} q must be positive")
    if max_gain_db is not None and gain > max_gain_db:
        raise ActiveSpeakerConfigError(
            f"{label} gain must not exceed {max_gain_db} dB"
        )
    return {"biquad_type": biquad_type, "freq": freq, "q": q, "gain": gain}


def _validated_linearization(
    preset: ActiveSpeakerPreset,
    linearization: Mapping[str, Sequence[Mapping[str, Any]]] | None,
) -> dict[str, list[dict[str, Any]]]:
    safe: dict[str, list[dict[str, Any]]] = {}
    for role, filters in (linearization or {}).items():
        if role not in required_driver_roles(preset.way_count):
            continue
        if not isinstance(filters, Sequence) or isinstance(filters, (str, bytes)):
            raise ActiveSpeakerConfigError(
                f"linearization filters for {role} must be a list"
            )
        role_filters: list[dict[str, Any]] = []
        for entry in filters:
            role_filters.append(_validated_biquad_entry(
                entry,
                label=f"linearization {role}",
                allowed_types=LINEARIZATION_BIQUAD_TYPES,
                max_gain_db=None,
            ))
        _validate_linearization_shelf_structure(role, role_filters)
        if role_filters:
            safe[role] = role_filters
    return safe


# The blend correction is CUTS-ONLY. A refusal and not a clamp, because a positive gain means the persisted record was
# not written by its claimed owner.
MAX_BLEND_CORRECTION_GAIN_DB = 0.0

_BLEND_CORRECTION_BIQUAD_TYPES = frozenset({"Peaking"})


def _validated_blend_correction(
    blend_correction: Sequence[Mapping[str, Any]] | None,
) -> list[dict[str, Any]]:
    """Re-validate the crossover blend region's correction, emitted on the stereo program bus before the split mixer.
    Peaking only: a shelf across a two-octave blend would re-level the region, which is the trim's job.
    """

    if blend_correction is None:
        return []
    if (
        not isinstance(blend_correction, Sequence)
        or isinstance(blend_correction, (str, bytes))
    ):
        raise ActiveSpeakerConfigError("blend correction must be a list")
    return [
        _validated_biquad_entry(
            entry,
            label="blend correction",
            allowed_types=_BLEND_CORRECTION_BIQUAD_TYPES,
            max_gain_db=MAX_BLEND_CORRECTION_GAIN_DB,
        )
        for entry in blend_correction
    ]


def _validate_linearization_shelf_structure(
    role: str, role_filters: list[dict[str, Any]],
) -> None:
    """Refuse a shelf outside the two legal places: one LEADING shelf, and, only after a Lowshelf lead, one TRAILING
    Highshelf taper. Any other placement would put a duplicate filter name in the graph.
    """
    n = len(role_filters)
    for i, entry in enumerate(role_filters):
        biquad_type = entry["biquad_type"]
        if (
            biquad_type in SHELF_BIQUAD_TYPES
            and linearization_slot(i, n, role_filters) == "peak"
        ):
            raise ActiveSpeakerConfigError(
                f"linearization shelf placement for {role} is invalid: a "
                f"{biquad_type} may only appear as the leading filter, or (a "
                f"Highshelf taper) as the trailing filter after a Lowshelf lead"
            )


def _driver_linearization_chain_names(
    linearization: dict[str, list[dict[str, Any]]],
    role: str,
) -> list[str]:
    """The filter names of ``role``'s linearization stage, IN INPUT ORDER."""

    filters = linearization.get(role) or []
    names: list[str] = []
    peak_index = 0
    count = len(filters)
    for i in range(count):
        slot = linearization_slot(i, count, filters)
        if slot == "shelf":
            names.append(driver_linearization_shelf_name(role))
        elif slot == "taper":
            names.append(driver_linearization_taper_name(role))
        else:
            peak_index += 1
            names.append(driver_linearization_peak_name(role, peak_index))
    return names


def _emit_driver_linearization_definitions(
    linearization: dict[str, list[dict[str, Any]]],
) -> list[str]:
    """Definitions for every role's linearization filters.

    A shelf entry's own ``q`` is dropped: ``emit_filter_spec`` spells every shelf at the one Butterworth ``SHELF_Q``
    the fit engine designed it at, and honouring a stray value would emit a shelf no evaluator in the fit loop can
    see. Names follow ``_driver_linearization_chain_names``, so definitions and pipeline names agree.
    """

    lines: list[str] = []
    for role, filters in linearization.items():
        peak_index = 0
        count = len(filters)
        for i, entry in enumerate(filters):
            slot = linearization_slot(i, count, filters)
            if slot == "shelf":
                spec = FilterSpec(
                    name=driver_linearization_shelf_name(role),
                    biquad_type=entry["biquad_type"],
                    freq=entry["freq"],
                    gain=entry["gain"],
                )
            elif slot == "taper":
                spec = FilterSpec(
                    name=driver_linearization_taper_name(role),
                    biquad_type="Highshelf",
                    freq=entry["freq"],
                    gain=entry["gain"],
                )
            else:
                peak_index += 1
                spec = FilterSpec(
                    name=driver_linearization_peak_name(role, peak_index),
                    biquad_type="Peaking",
                    freq=entry["freq"],
                    gain=entry["gain"],
                    q=entry["q"],
                )
            lines.extend(emit_filter_spec(spec))
    return lines


def _emit_baseline_driver_definitions(
    preset: ActiveSpeakerPreset,
    *,
    corrections: dict[str, dict[str, float | bool]],
    linearization: dict[str, list[dict[str, Any]]] | None = None,
) -> list[str]:
    lines: list[str] = []
    for region in _ordered_regions(preset):
        lines.extend(emit_linkwitz_riley(
            _crossover_filter_name(region.lower_driver, region, highpass=False),
            highpass=False,
            freq_hz=region.fc_hz,
            order=region.order,
        ))
        lines.extend(emit_linkwitz_riley(
            _crossover_filter_name(region.upper_driver, region, highpass=True),
            highpass=True,
            freq_hz=region.fc_hz,
            order=region.order,
        ))
    lines.extend(_emit_driver_linearization_definitions(linearization or {}))
    sub = preset.local_subwoofer
    lines.extend(_emit_bass_management_hp_definition(preset))
    for role in required_driver_roles(preset.way_count):
        delay_ms = _correction_value(corrections, role, "delay_ms", 0.0)
        gain_db = _correction_value(corrections, role, "gain_db", 0.0)
        inverted = _correction_bool(corrections, role, "inverted")
        lines.extend(emit_delay_filter(driver_delay_name(role), delay_ms=delay_ms))
        lines.extend(emit_gain_filter(
            driver_baseline_gain_name(role),
            gain_db,
            inverted=inverted,
        ))
        lines.extend(_emit_limiter_filter(
            driver_baseline_limiter_name(role),
            clip_limit_db=BASELINE_LIMITER_CLIP_LIMIT_DB,
        ))
    if sub is not None:
        lines.extend(_emit_sub_baseline_definitions(sub.crossover_fc_hz))
    return lines


def _emit_bass_management_hp_definition(preset: ActiveSpeakerPreset) -> list[str]:
    """The LR4 high-pass on the lowest driver, the upper half of the one sub crossover."""
    sub = preset.local_subwoofer
    if sub is None:
        return []
    return emit_linkwitz_riley(
        bass_management_hp_name(lowest_driver_role(preset.way_count)),
        highpass=True,
        freq_hz=sub.crossover_fc_hz,
        order=SUB_CROSSOVER_ORDER,
    )


def _emit_sub_baseline_definitions(crossover_fc_hz: float) -> list[str]:
    """The local sub's band-limit and protection: the LR4 low-pass at the bass-management corner, a ``gain <= 0`` and
    the limiter.
    """
    return [
        *emit_linkwitz_riley(
            sub_lowpass_name(),
            highpass=False,
            freq_hz=crossover_fc_hz,
            order=SUB_CROSSOVER_ORDER,
        ),
        *emit_gain_filter(sub_baseline_gain_name(), 0.0),
        *_emit_limiter_filter(
            sub_baseline_limiter_name(),
            clip_limit_db=BASELINE_LIMITER_CLIP_LIMIT_DB,
        ),
    ]


def _emit_baseline_filter_definitions(
    preset: ActiveSpeakerPreset,
    *,
    headroom_db: float,
    corrections: dict[str, dict[str, float | bool]],
    room_peqs: Sequence[PeqFilter] = (),
    preference_filters: Sequence[FilterSpec] = (),
    linearization: dict[str, list[dict[str, Any]]] | None = None,
    blend_correction: Sequence[Mapping[str, Any]] = (),
) -> str:
    lines: list[str] = []
    room_peqs = tuple(room_peqs)
    for i, peq in enumerate(room_peqs, start=1):
        lines.extend(
            emit_peaking_biquad(
                room_peq_name(i),
                freq=peq.freq,
                q=peq.q,
                gain=peq.gain,
            )
        )
    for i, entry in enumerate(blend_correction, start=1):
        lines.extend(
            emit_peaking_biquad(
                blend_correction_name(i),
                freq=float(entry["freq"]),
                q=float(entry["q"]),
                gain=float(entry["gain"]),
            )
        )
    # The active graph's one place for common attenuation: the charge the emitter measures on its own final graph
    # (`program_headroom.charge_db`, ADR-0385), the household's output trim included. PRE-SPLIT, because every branch
    # sees the same program. Every judge reads this charge back off the graph (#5909).
    #
    # Always emitted, at 0 dB too: folding the trim into its value keeps a flat-window crossing a parameter write,
    # where adding a filter would step the gain by the whole trim, un-ducked, the moment a band crosses ±0.05 dB.
    headroom_gain_db = 0.0 if headroom_db == 0 else -headroom_db
    lines.extend(
        emit_gain_filter(
            "active_baseline_headroom",
            headroom_gain_db,
        )
    )
    lines.extend(_emit_baseline_driver_definitions(
        preset,
        corrections=corrections,
        linearization=linearization,
    ))
    for spec in preference_filters:
        lines.extend(emit_filter_spec(spec))
    return "\n".join(lines)


def _emit_program_filter_definitions(
    preset: ActiveSpeakerPreset,
    protection_sections_by_role: Mapping[str, Sequence[CrossoverSection]],
) -> str:
    # 0 dB: the session-volume plan and admission share main_volume + program peak as the effective peak, so the graph
    # hides no attenuation. The sign stays because session records hash the graph.
    lines = emit_gain_filter("active_startup_headroom", -0.0)
    for role in required_driver_roles(preset.way_count):
        for index, section in enumerate(protection_sections_by_role[role]):
            lines.extend(emit_linkwitz_riley(
                program_protection_name(role, index),
                highpass=section.highpass,
                freq_hz=section.fc_hz,
                order=section.order,
            ))
        lines.extend(_emit_limiter_filter(
            driver_limiter_name(role),
            clip_limit_db=STARTUP_LIMITER_CLIP_LIMIT_DB,
        ))
    for index in range(_output_count(preset)):
        lines.extend(emit_gain_filter(output_commission_mute_name(index), 0.0))
    return "\n".join(lines)
