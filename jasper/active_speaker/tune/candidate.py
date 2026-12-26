# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Measured crossover candidates and their graph proof.

Polarity rides the per-driver Gain filter; the split mixer must stay a no-op inverter, so the two stages cannot cancel
the intended inversion. Absent alignment preserves the source preset's delay and polarity.
"""

from __future__ import annotations

import dataclasses
import json
import math
from dataclasses import dataclass, field
from typing import Any, Mapping, NoReturn, Sequence

from jasper.active_speaker.declaration.preset import (
    SIDES_BY_LAYOUT, ActiveSpeakerConfigError, ActiveSpeakerPreset, CrossoverRegion, declared_role_delays,
    required_driver_roles,
)
from jasper.active_speaker.graph.emit.baseline import emit_active_speaker_baseline_config
from jasper.active_speaker.graph.emit.rear import _rear_stage_channels
from jasper.active_speaker.graph.emit.topology import _channels_for_role, role_polarity
from jasper.active_speaker.graph.layer_identity import filter_params, filter_type
from jasper.active_speaker.graph.names import driver_delay_name as _driver_delay_name
from jasper.active_speaker.graph.predicates import unprotected_tweeter_outputs, view_from_yaml_dict
from jasper.active_speaker.graph.rear_stage import REAR_CALIBRATION_INVALID, RearCalibrationError, read_rear_calibration
from jasper.active_speaker.plan.programs import PROGRAM_DOCUMENT_ORDER
from jasper.active_speaker.plan.vocabulary import POLARITY_INVERT, POLARITY_KEEP
from jasper.audio_measurement.evidence_identity import EvidenceIdentityError, json_fingerprint
from jasper.audio_measurement.response.null_walk import MAX_DSP_DELAY_US
from jasper.audio_measurement.response.room_boundary import CEILING_SOURCES, ROOM_BOUNDARY_MAX_HZ, ROOM_BOUNDARY_MIN_HZ
from jasper.bass_extension.dynamic import DynamicBassDescriptorError, validate_dynamic_bass_descriptor
from jasper.camilla.config_contract import DEFAULT_SAMPLE_RATE, VolumeLimitViolation, check_volume_limit
from jasper.camilla.emit import fmt
from jasper.camilla.graph_yaml import load_graph_yaml
from jasper.platform.biquad import (
    EVALUABLE_HZ_MAX, EVALUABLE_HZ_MIN, EVALUABLE_Q_MAX, EVALUABLE_Q_MIN, PeqFilter, total_positive_boost_db,
)
from jasper.platform.driver_gain import DRIVER_TRIM_MIN_DB
from jasper.platform.json_fields import canonical_json_bytes, finite_float, freeze_json, require_sha256_hex

SCHEMA_VERSION = 1
CANDIDATE_KIND = "jts_measured_crossover_candidate_v2"

_POLARITY_VALUES = frozenset({POLARITY_KEEP, POLARITY_INVERT})

# to_dict writes each optional field, empty or not, and from_mapping requires each one.
_OPTIONAL_FIELD_TYPES = {field.name: field.type for row in PROGRAM_DOCUMENT_ORDER for field in row.candidate_fields}

_ROOM_CORRECTION_KEYS = frozenset({
    "sides",
    "ceiling_hz",
    "ceiling_source",
    "basis",
    "boost_db_total",
    "level_cost_db",
})
ROOM_MEDIAN_FIELD = "room_median_sha256"
_ROOM_BASIS_KEYS = frozenset({"round_id", ROOM_MEDIAN_FIELD, "admitted_boosts_hz"})
_ROOM_FILTER_KEYS = frozenset({"freq", "q", "gain"})
_ROOM_INVALID = "room_correction_invalid"
#: A rear section on a speaker where not every side is a cardioid cabinet (ADR-0481).
REAR_TOPOLOGY_UNSUPPORTED = "rear_calibration_topology_unsupported"


def linearization_filters_by_role(
    linearization_mapping: Mapping[str, Any],
) -> dict[str, list[dict[str, Any]]]:
    out: dict[str, list[dict[str, Any]]] = {}
    for role, fit in (linearization_mapping or {}).items():
        if not isinstance(fit, Mapping):
            continue
        filters = fit.get("filters")
        if not isinstance(filters, Sequence) or isinstance(filters, (str, bytes)):
            continue
        out[str(role)] = [
            dict(entry) for entry in filters if isinstance(entry, Mapping)
        ]
    return out


class MeasuredCrossoverCandidateError(ValueError):
    def __init__(self, code: str, detail: str | None = None) -> None:
        super().__init__(detail or code)
        self.code = code
        self.detail = detail if detail is not None else code


def _refuse(code: str, detail: str) -> NoReturn:
    raise MeasuredCrossoverCandidateError(code, detail)


def _json_copy(value: Any, *, field: str) -> Any:
    """An exact JSON copy with sorted keys: the text of the emitted graph follows their order."""
    return json.loads(canonical_json_bytes(freeze_json(value, field=field)))


def _region_for_role(preset: ActiveSpeakerPreset, role: str) -> CrossoverRegion:
    """The one crossover region that owns ``role``; more than one refuses."""

    matches = [
        region
        for region in preset.crossover_regions
        if role in (region.lower_driver, region.upper_driver)
    ]
    if len(matches) != 1:
        _refuse(
            "delay_role_ambiguous",
            f"driver role {role!r} must identify exactly one crossover region",
        )
    return matches[0]


def _validated_rear_calibration(
    raw: Mapping[str, Any], preset: ActiveSpeakerPreset
) -> dict[str, Any]:
    """One document drives every side's cabinet (ADR-0480, ADR-0481)."""
    if not _rear_stage_channels(preset):
        _refuse(
            REAR_TOPOLOGY_UNSUPPORTED,
            "rear calibration needs every side to be a cabinet of one front woofer, "
            "one rear woofer and one tweeter",
        )
    try:
        return read_rear_calibration(raw, sample_rate=DEFAULT_SAMPLE_RATE)
    except RearCalibrationError as exc:
        _refuse(REAR_CALIBRATION_INVALID, str(exc))


def _validated_room_correction(
    raw: Mapping[str, Any], *, layout_sides: tuple[str, ...]
) -> Mapping[str, Any]:
    """The room PEQ set ``raw`` claims, refused whole if its shape or its own sums are wrong. The room prescription
    door reports its taste thresholds (`See ADR-0461`).
    """

    if not raw:
        return {}
    if set(raw) != _ROOM_CORRECTION_KEYS:
        _refuse(
            _ROOM_INVALID,
            f"room_correction keys must be exactly {sorted(_ROOM_CORRECTION_KEYS)}",
        )
    ceiling_hz = finite_float(raw["ceiling_hz"])
    if (
        ceiling_hz is None
        or not ROOM_BOUNDARY_MIN_HZ <= ceiling_hz <= ROOM_BOUNDARY_MAX_HZ
    ):
        _refuse(
            _ROOM_INVALID,
            "ceiling_hz must be within "
            f"{ROOM_BOUNDARY_MIN_HZ}..{ROOM_BOUNDARY_MAX_HZ} Hz",
        )
    if raw["ceiling_source"] not in CEILING_SOURCES:
        _refuse(
            _ROOM_INVALID,
            f"ceiling_source must be one of {sorted(CEILING_SOURCES)}",
        )
    basis = raw["basis"]
    if not isinstance(basis, Mapping) or set(basis) != _ROOM_BASIS_KEYS:
        _refuse(
            _ROOM_INVALID,
            f"basis keys must be exactly {sorted(_ROOM_BASIS_KEYS)}",
        )
    if not isinstance(basis["round_id"], str) or not basis["round_id"].strip():
        _refuse(_ROOM_INVALID, "basis.round_id must be a non-empty string")
    try:
        require_sha256_hex(basis[ROOM_MEDIAN_FIELD], field=f"basis.{ROOM_MEDIAN_FIELD}")
    except ValueError as exc:
        _refuse(_ROOM_INVALID, str(exc))
    admitted = basis["admitted_boosts_hz"]
    if not isinstance(admitted, list) or any(finite_float(value) is None for value in admitted):
        _refuse(_ROOM_INVALID, "basis.admitted_boosts_hz must be a list of finite numbers")
    sides = raw["sides"]
    if not isinstance(sides, Mapping) or set(sides) != set(layout_sides):
        _refuse(
            _ROOM_INVALID,
            f"sides must cover exactly {sorted(layout_sides)}",
        )
    side_boosts: list[float] = []
    for side in layout_sides:
        filters = sides[side]
        if not isinstance(filters, list):
            _refuse(_ROOM_INVALID, f"side {side!r} must be a list of filters")
        peqs: list[PeqFilter] = []
        for entry in filters:
            if not isinstance(entry, Mapping) or set(entry) != _ROOM_FILTER_KEYS:
                _refuse(
                    _ROOM_INVALID,
                    f"side {side!r} filter keys must be exactly "
                    f"{sorted(_ROOM_FILTER_KEYS)}",
                )
            freq = finite_float(entry["freq"])
            q = finite_float(entry["q"])
            gain = finite_float(entry["gain"])
            if freq is None or q is None or gain is None:
                _refuse(
                    _ROOM_INVALID,
                    f"side {side!r} filter values must be finite numbers",
                )
            # The emitter writes room PEQs unchecked; this is their realisable range.
            if not (EVALUABLE_HZ_MIN <= freq <= EVALUABLE_HZ_MAX and EVALUABLE_Q_MIN <= q <= EVALUABLE_Q_MAX):
                _refuse(
                    _ROOM_INVALID,
                    f"side {side!r} filter must sit within {EVALUABLE_HZ_MIN:g}..{EVALUABLE_HZ_MAX:g} Hz "
                    f"at Q {EVALUABLE_Q_MIN:g}..{EVALUABLE_Q_MAX:g}",
                )
            peqs.append(PeqFilter(freq=freq, q=q, gain=gain))
        side_boosts.append(total_positive_boost_db(peqs))
    # One list plays on every side, so the record must say so. See ADR-0467.
    unequal = [side for side in layout_sides if sides[side] != sides[layout_sides[0]]]
    if unequal:
        _refuse(
            _ROOM_INVALID,
            f"sides {sorted(layout_sides)} must carry the same filters in the same "
            f"order: one room list plays on every side, and {unequal} differ "
            f"from {layout_sides[0]!r}",
        )
    boost_db_total = finite_float(raw["boost_db_total"])
    if boost_db_total is None or not math.isclose(
        boost_db_total, max(side_boosts), abs_tol=1e-9
    ):
        _refuse(
            _ROOM_INVALID,
            "boost_db_total must equal the largest per-side positive gain sum",
        )
    level_cost_db = finite_float(raw["level_cost_db"])
    if level_cost_db is None or not math.isclose(
        level_cost_db, boost_db_total, abs_tol=1e-9
    ):
        _refuse(_ROOM_INVALID, "level_cost_db must equal boost_db_total")
    return raw


@dataclass(frozen=True)
class MeasuredCrossoverAlignment:
    """Optional measured delay/polarity refinement for one crossover region; the three fields travel together or not
    at all.

    ``delay_us`` is a non-negative magnitude and ``delay_role`` names the branch that receives the DSP ``Delay``
    filter. ``polarity`` always describes the region's *upper* driver relative to its lower one: ``"keep"`` leaves the
    persisted polarity, ``"invert"`` flips it.
    """

    delay_us: float | None = None
    delay_role: str | None = None
    polarity: str | None = None

    def __post_init__(self) -> None:
        present = (
            self.delay_us is not None,
            self.delay_role is not None,
            self.polarity is not None,
        )
        if any(present) and not all(present):
            _refuse(
                "alignment_partial",
                "delay_us, delay_role, and polarity must be supplied together "
                "or not at all",
            )
        if self.delay_us is None:
            return
        if (
            isinstance(self.delay_us, bool)
            or not isinstance(self.delay_us, (int, float))
            or not math.isfinite(float(self.delay_us))
        ):
            _refuse("delay_us_invalid", "delay_us must be a finite number")
        delay_us = float(self.delay_us)
        if not 0.0 <= delay_us <= MAX_DSP_DELAY_US:
            _refuse(
                "delay_us_out_of_range",
                f"delay_us must be between 0 and {MAX_DSP_DELAY_US:.0f}",
            )
        object.__setattr__(self, "delay_us", delay_us)
        if not isinstance(self.delay_role, str) or not self.delay_role.strip():
            _refuse("delay_role_invalid", "delay_role must be a non-empty string")
        if self.polarity not in _POLARITY_VALUES:
            _refuse(
                "polarity_invalid",
                f"polarity must be one of {sorted(_POLARITY_VALUES)}",
            )

    def to_dict(self) -> dict[str, Any]:
        return {
            "delay_us": self.delay_us,
            "delay_role": self.delay_role,
            "polarity": self.polarity,
        }


_NO_ALIGNMENT = MeasuredCrossoverAlignment()


@dataclass(frozen=True)
class MeasuredCrossoverCandidate:
    """A measured-crossover proposal: required trims and optional layers. An optional field joins the fingerprint only
    when it is not empty.

    ``linearization`` entries come in two shapes: a FITTED role (``drivers.fit.LinearizationFit.to_dict``) and a
    COMPOSED role (``filters`` only, from ``rounds.prescription.compose.compose_candidate``), so a reader must treat a fit-quality
    key as OPTIONAL.

    ``exclusion_evidence`` is ``{"trusted_floor_hz"}``: the floor below which the speaker sections' gated woofer
    evidence is not trusted, so where the room layer stops (ADR-0256 rule 1, ADR-0424).

    ``blend_correction`` is a flat ``[{biquad_type, freq, q, gain}, ...]`` list emitted pre-split on the stereo bus,
    because it describes the SUM and not a driver.

    ``room_correction`` is the modal-band PEQ set ``{"sides": {side: [{freq, q, gain}, ...]}, "ceiling_hz",
    "ceiling_source", "basis", "boost_db_total", "level_cost_db"}``; ``basis`` names the round and the ``room.json``
    median digest it was prescribed from.

    ``rear_calibration`` is the speaker's one ``jts_rear_calibration`` document (ADR-0480, ADR-0481). Present, the
    baseline emitter compiles it into every side's cardioid stage and the rear woofers play; absent, the rear outputs
    stay terminally muted.
    """

    program_id: str
    analysis: Mapping[str, Any]
    source_preset: ActiveSpeakerPreset
    role_attenuations_db: Mapping[str, float]
    alignment: MeasuredCrossoverAlignment = _NO_ALIGNMENT
    linearization: Mapping[str, Any] = field(default_factory=dict)
    exclusion_evidence: Mapping[str, Any] = field(default_factory=dict)
    blend_correction: Sequence[Mapping[str, Any]] = ()
    room_correction: Mapping[str, Any] = field(default_factory=dict)
    bass_extension: Mapping[str, Any] = field(default_factory=dict)
    rear_calibration: Mapping[str, Any] = field(default_factory=dict)
    fingerprint: str = field(init=False, repr=False)

    def __post_init__(self) -> None:
        if not isinstance(self.program_id, str) or not self.program_id.strip():
            _refuse("program_id_invalid", "program_id must be a non-empty string")
        if not isinstance(self.analysis, Mapping) or not self.analysis:
            _refuse("analysis_invalid", "analysis must be a non-empty mapping")
        if not isinstance(self.source_preset, ActiveSpeakerPreset):
            _refuse("source_preset_invalid", "source_preset must be ActiveSpeakerPreset")
        try:
            self.source_preset.validate()
        except ActiveSpeakerConfigError as exc:
            _refuse("source_preset_invalid", str(exc))
        if not isinstance(self.alignment, MeasuredCrossoverAlignment):
            _refuse(
                "alignment_invalid", "alignment must be MeasuredCrossoverAlignment"
            )
        roles = required_driver_roles(self.source_preset.way_count)
        if not isinstance(self.role_attenuations_db, Mapping) or set(
            self.role_attenuations_db
        ) != set(roles):
            _refuse(
                "role_attenuations_incomplete",
                "role_attenuations_db must cover exactly the preset's driver roles",
            )
        normalized_trims: dict[str, float] = {}
        for role in roles:
            value = self.role_attenuations_db[role]
            if (
                isinstance(value, bool)
                or not isinstance(value, (int, float))
                or not math.isfinite(float(value))
                or float(value) > 0.0
                or float(value) < DRIVER_TRIM_MIN_DB
            ):
                _refuse(
                    "attenuation_out_of_range",
                    f"attenuation for {role!r} must be between "
                    f"{DRIVER_TRIM_MIN_DB} and 0 dB",
                )
            normalized_trims[role] = float(value)
        object.__setattr__(self, "role_attenuations_db", normalized_trims)
        if self.alignment.delay_role is not None:
            if self.alignment.delay_role not in roles:
                _refuse(
                    "delay_role_unknown",
                    "delay_role must be one of the preset's declared driver roles",
                )
            _region_for_role(self.source_preset, self.alignment.delay_role)
        try:
            frozen_analysis = _json_copy(self.analysis, field="analysis")
        except ValueError as exc:
            _refuse("analysis_invalid", f"analysis must be exact JSON data: {exc}")
        object.__setattr__(self, "analysis", frozen_analysis)
        for name in (k for k, kind in _OPTIONAL_FIELD_TYPES.items() if kind is dict):
            value = getattr(self, name)
            if not isinstance(value, Mapping):
                _refuse(f"{name}_invalid", f"{name} must be a mapping")
            try:
                frozen = _json_copy(value, field=name)
            except ValueError as exc:
                _refuse(f"{name}_invalid", f"{name} must be exact JSON data: {exc}")
            object.__setattr__(self, name, frozen)
        object.__setattr__(
            self,
            "room_correction",
            _validated_room_correction(
                self.room_correction,
                layout_sides=SIDES_BY_LAYOUT[self.source_preset.channel_map.layout],
            ),
        )
        if self.bass_extension:
            try:
                dynamic_bass = validate_dynamic_bass_descriptor(self.bass_extension)
            except DynamicBassDescriptorError as exc:
                _refuse(exc.code, str(exc))
            object.__setattr__(self, "bass_extension", dynamic_bass)
        if self.rear_calibration:
            document = _validated_rear_calibration(
                self.rear_calibration, self.source_preset,
            )
            object.__setattr__(self, "rear_calibration", document)
        # Cuts-only is enforced at the emitter boundary (``graph.emit.filters._validated_blend_correction``).
        if (
            not isinstance(self.blend_correction, Sequence)
            or isinstance(self.blend_correction, (str, bytes, Mapping))
        ):
            _refuse("blend_correction_invalid", "blend_correction must be a list")
        try:
            frozen_blend = _json_copy([dict(entry) for entry in self.blend_correction], field="blend_correction")
        except (AttributeError, TypeError, ValueError) as exc:
            _refuse(
                "blend_correction_invalid",
                f"blend_correction must be exact JSON data: {exc}",
            )
        object.__setattr__(self, "blend_correction", frozen_blend)
        try:
            fingerprint = json_fingerprint(self._core())
        except EvidenceIdentityError as exc:
            _refuse("candidate_invalid", str(exc))
        object.__setattr__(self, "fingerprint", fingerprint)

    def _core(self) -> dict[str, Any]:
        core: dict[str, Any] = {
            "schema_version": SCHEMA_VERSION,
            "kind": CANDIDATE_KIND,
            "program_id": self.program_id,
            "analysis": self.analysis,
            "source_preset": self.source_preset.to_dict(),
            "role_attenuations_db": dict(self.role_attenuations_db),
            "alignment": self.alignment.to_dict(),
        }
        if self.linearization:
            core["linearization"] = dict(self.linearization)
        if self.exclusion_evidence:
            core["exclusion_evidence"] = dict(self.exclusion_evidence)
        if self.blend_correction:
            core["blend_correction"] = [dict(f) for f in self.blend_correction]
        if self.room_correction:
            core["room_correction"] = dict(self.room_correction)
        if self.bass_extension:
            core["bass_extension"] = dict(self.bass_extension)
        if self.rear_calibration:
            core["rear_calibration"] = dict(self.rear_calibration)
        return core

    def to_dict(self) -> dict[str, Any]:
        payload = self._core()
        for key, empty in _OPTIONAL_FIELD_TYPES.items():
            payload.setdefault(key, empty())
        return {**payload, "fingerprint": self.fingerprint}

    def driver_corrections(self) -> dict[str, dict[str, float | bool]]:
        return driver_corrections(self)

    @classmethod
    def from_mapping(cls, raw: Any) -> "MeasuredCrossoverCandidate":
        """Reopen one persisted candidate, which must reproduce its persisted fingerprint."""

        required = {
            "schema_version",
            "kind",
            "program_id",
            "analysis",
            "source_preset",
            "role_attenuations_db",
            "alignment",
            "fingerprint",
            *_OPTIONAL_FIELD_TYPES,
        }
        if not isinstance(raw, Mapping) or set(raw) != required:
            _refuse(
                "candidate_malformed",
                "measured crossover candidate has unknown or missing fields",
            )
        if (
            raw.get("schema_version") != SCHEMA_VERSION
            or raw.get("kind") != CANDIDATE_KIND
        ):
            _refuse(
                "candidate_schema_unsupported",
                "measured crossover candidate schema/kind is unsupported",
            )
        alignment_raw = raw["alignment"]
        if not isinstance(alignment_raw, Mapping) or set(alignment_raw) != {
            "delay_us",
            "delay_role",
            "polarity",
        }:
            _refuse("alignment_malformed", "candidate alignment is malformed")
        if not isinstance(raw["role_attenuations_db"], Mapping):
            _refuse(
                "role_attenuations_malformed", "candidate attenuations are malformed"
            )
        for name, kind in _OPTIONAL_FIELD_TYPES.items():
            value = raw[name]
            if kind is list:
                if not isinstance(value, Sequence) or isinstance(value, (str, bytes, Mapping)):
                    _refuse(f"{name}_malformed", f"candidate {name} is malformed")
            elif not isinstance(value, Mapping):
                _refuse(f"{name}_malformed", f"candidate {name} is malformed")
        try:
            candidate = cls(
                program_id=str(raw["program_id"]),
                analysis=raw["analysis"],
                source_preset=ActiveSpeakerPreset.from_mapping(raw["source_preset"]),
                role_attenuations_db=dict(raw["role_attenuations_db"]),
                alignment=MeasuredCrossoverAlignment(
                    delay_us=alignment_raw["delay_us"],
                    delay_role=alignment_raw["delay_role"],
                    polarity=alignment_raw["polarity"],
                ),
                **{name: kind(raw[name]) for name, kind in _OPTIONAL_FIELD_TYPES.items()},
            )
        except (TypeError, ActiveSpeakerConfigError) as exc:
            raise MeasuredCrossoverCandidateError(
                "candidate_malformed", str(exc)
            ) from exc
        if candidate.fingerprint != raw["fingerprint"]:
            _refuse(
                "candidate_tampered",
                "persisted measured crossover candidate does not match its "
                "declared result",
            )
        return candidate


def room_peqs_from_correction(
    room_correction: Mapping[str, Any],
    preset: ActiveSpeakerPreset,
) -> tuple[PeqFilter, ...]:
    """Every side carries the same list (ADR-0467), so the first side's is it."""

    if not room_correction:
        return ()
    correction = _validated_room_correction(
        room_correction,
        layout_sides=SIDES_BY_LAYOUT[preset.channel_map.layout],
    )
    side = SIDES_BY_LAYOUT[preset.channel_map.layout][0]
    return tuple(
        PeqFilter(
            freq=float(entry["freq"]),
            q=float(entry["q"]),
            gain=float(entry["gain"]),
        )
        for entry in correction["sides"][side]
    )


def candidate_room_peqs(
    candidate: MeasuredCrossoverCandidate,
) -> tuple[PeqFilter, ...]:
    return room_peqs_from_correction(
        candidate.room_correction,
        candidate.source_preset,
    )


def candidate_on_declaration(
    candidate: MeasuredCrossoverCandidate, preset: ActiveSpeakerPreset,
) -> MeasuredCrossoverCandidate:
    return dataclasses.replace(candidate, source_preset=dataclasses.replace(
        preset, crossover_regions=candidate.source_preset.crossover_regions,
    ))


def quantized_delay_ms(delay_us: float) -> float:
    """The one µs to ms quantizer of a ``Delay`` filter, shared by the candidate's preset and its graph proof. A
    second recipe such as ``round(µs/1000, 6)`` disagrees on about 0.4% of the range and refuses a good graph.
    """
    return float(fmt(delay_us / 1000.0))


def effective_preset(candidate: MeasuredCrossoverCandidate) -> ActiveSpeakerPreset:
    """The preset with the candidate's alignment written into its region fields. ``upper_polarity`` flips only when
    ``polarity == "invert"``.
    """

    alignment = candidate.alignment
    if alignment.delay_role is None:
        return candidate.source_preset
    assert alignment.delay_us is not None  # __post_init__ enforces all-or-nothing
    region = _region_for_role(candidate.source_preset, alignment.delay_role)
    upper_polarity = region.upper_polarity
    if alignment.polarity == POLARITY_INVERT:
        upper_polarity = (
            "non-inverted" if region.upper_polarity == "inverted" else "inverted"
        )
    updated_region = dataclasses.replace(
        region,
        delay_target_driver=alignment.delay_role,
        delay_ms=quantized_delay_ms(alignment.delay_us),
        upper_polarity=upper_polarity,
    )
    updated_regions = tuple(
        updated_region if existing.id == region.id else existing
        for existing in candidate.source_preset.crossover_regions
    )
    updated = dataclasses.replace(
        candidate.source_preset, crossover_regions=updated_regions
    )
    try:
        updated.validate()
    except ActiveSpeakerConfigError as exc:
        _refuse("effective_preset_invalid", str(exc))
    return updated


def driver_corrections(
    candidate: MeasuredCrossoverCandidate,
) -> dict[str, dict[str, float | bool]]:
    preset = effective_preset(candidate)
    polarity = role_polarity(preset)
    roles = required_driver_roles(preset.way_count)
    delays = declared_role_delays(preset)
    return {
        role: {
            "gain_db": candidate.role_attenuations_db[role],
            "delay_ms": delays.get(role, 0.0),
            "inverted": polarity[role],
        }
        for role in roles
    }


def compile_candidate_config(
    candidate: MeasuredCrossoverCandidate,
    *,
    playback_device: str,
    **emit_kwargs: Any,
) -> str:
    """Compile the candidate's baseline YAML. Delay and inversion come from ``corrections`` only; the split mixer
    never inverts.
    """

    preset = effective_preset(candidate)
    corrections = driver_corrections(candidate)
    linearization = linearization_filters_by_role(candidate.linearization)
    return emit_active_speaker_baseline_config(
        preset,
        playback_device=playback_device,
        corrections=corrections,
        linearization=linearization,
        blend_correction=list(candidate.blend_correction),
        bass_extension=candidate.bass_extension,
        rear_calibration=candidate.rear_calibration,
        **emit_kwargs,
    )


def prove_candidate_config(candidate: MeasuredCrossoverCandidate, yaml_text: str) -> None:
    """Re-prove a compiled candidate graph before it is applied: a second check, independent of the emitter, that the
    graph keeps its volume ceiling, that every tweeter output keeps its protective high-pass, and that an aligned
    candidate binds exactly one ``Delay`` filter for ``delay_role``, on that role's channels, at ``delay_us``.
    """

    try:
        check_volume_limit(yaml_text)
    except VolumeLimitViolation as exc:
        _refuse(exc.code, str(exc))
    preset = effective_preset(candidate)
    parsed = load_graph_yaml(yaml_text)
    unprotected = unprotected_tweeter_outputs(
        view_from_yaml_dict(parsed), tweeter_channels=set(_channels_for_role(preset, "tweeter")),
    )
    if unprotected:
        _refuse(
            "tweeter_unprotected",
            "compiled candidate graph left tweeter output(s) unprotected: "
            + ", ".join(str(index) for index in unprotected),
        )

    delay_role, delay_us = candidate.alignment.delay_role, candidate.alignment.delay_us
    if delay_role is None:
        return
    assert delay_us is not None
    name, channels = _driver_delay_name(delay_role), _channels_for_role(preset, delay_role)
    params = filter_params(parsed, name)
    applied_on = [
        step.get("channels") for step in parsed["pipeline"] if step.get("type") == "Filter"
        for used in step.get("names") or () if used == name
    ]
    if (
        filter_type(parsed, name) != "Delay"
        or params.get("unit") != "ms"
        or finite_float(params.get("delay")) != quantized_delay_ms(delay_us)
        or applied_on != [channels]
    ):
        _refuse(
            "delay_graph_proof_failed",
            f"{name} must be one {quantized_delay_ms(delay_us)} ms Delay on channels {channels}; "
            f"the graph holds {params} on {applied_on}",
        )


def alignment_to_candidate_fields(
    timing: Mapping[str, Any], *, roles: Sequence[str],
) -> tuple[float | None, str | None, str | None]:
    """``(delay_us, delay_role, polarity)`` for a candidate.

    Sign contract: the input delay is ``(D_woofer − D_tweeter)``, so positive ⇒
    the TWEETER branch is delayed, negative ⇒ the woofer is. The output is a
    non-negative magnitude plus the delayed role. ``(None, None, None)`` when no
    alignment is trustworthy or there is a lone branch.
    """
    from jasper.audio_measurement.program_analysis.model import ALIGNMENT_OK, TIMING_NEEDS_MEASUREMENT  # lazy: import cost

    if timing.get("timing_verdict") == TIMING_NEEDS_MEASUREMENT:
        return None, None, None
    status, delay, measured_polarity = (timing.get(key) for key in ("alignment_status", "delay_us", "polarity"))
    polarity = POLARITY_INVERT if measured_polarity == "inverted" else POLARITY_KEEP
    if status != ALIGNMENT_OK or delay is None or len(roles) < 2:
        return None, None, None
    delay_us = float(delay)
    return abs(delay_us), roles[1] if delay_us >= 0 else roles[0], polarity
