# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Re-admit actual measurement WAVs against declared driver caps.

Driver programs retain per-segment isolated-driver admission. Summed programs
require a complete protected graph: runtime_contract proves topology, branch
headroom and wiring; a declared high-pass covers a high-frequency driver's
floor. Both paths attest actual PCM peak, schedule
silence and manifest agreement before verified playback.
"""

from __future__ import annotations

import logging
import math

from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, BinaryIO, Mapping

from jasper.audio_measurement.admission.excitation_admission import FrequencyBand
from jasper.audio_measurement.program import (
    PROGRAM_PHASE_CHECK,
    PROGRAM_PHASE_MEASURE,
    PROGRAM_PHASE_VERIFY,
    KIND_PILOT,
    KIND_SUMMED_SWEEP,
    PROGRAM_SAMPLE_RATE_HZ,
    ExcitationProgram,
    ProgramSegment,
    segment_emitted_band_hz,
)
import yaml

from jasper.audio_measurement.branch_program import is_branch_program
from jasper.platform.json_fields import require_sha256_hex
from jasper.platform.log_event import log_event
from jasper.bass_extension.dynamic import DynamicBassDescriptor, dynamic_bass_gain_reserve_db
from jasper.audio_routes.output_topology import OutputTopology
from jasper.platform.speaker_layout import measurement_target_id

from .camilla_names import STARTUP_MUTE_GAIN_DB, output_commission_mute_name, output_rear_pending_mute_name
from .graph_safety import (
    output_terminally_muted,
    protection_requirement_present,
    view_from_yaml_dict,
)
from .measurement import active_driver_targets, side_outputs
from .test_signal_plan import MIN_DRIVER_TEST_FREQUENCY_HZ
from .graph.active_verifier import ACTIVE_SPLIT_MIXER_PREFIX
from .graph.bass_extension import desired_graph_approved, prove_desired_graph
from .excitation_safety_plan import (
    ExcitationSafetyPlanError,
    ExcitationSafetyPlanRefusal,
    driver_excitation_limits,
    excitation_refusals,
    require_driver_measurement_inputs,
    resolve_driver_excitation_ceilings,
    effective_sweep_duration_limit_s,
)

logger = logging.getLogger(__name__)

# Out-of-segment energy on a program channel must sit below this RMS floor: a
# clean render is exact silence between stimuli, so any measurable energy here is
# a leak/tamper (contract: the attestation is about the artifact).
OUT_OF_SEGMENT_RMS_FLOOR_DBFS = -60.0

# The rendered per-channel true peak must match the manifest's declared peak
# (the loudest scheduled segment on that channel) within this tolerance. 0.5 dB
# absorbs int16 quantization while still catching gross composer/render drift.
CHANNEL_PEAK_TOLERANCE_DB = 0.5

_DBFS_FLOOR = 1e-12


class ProgramAdmissionRefusal(str, Enum):
    """Closed refusal vocabulary for one program admission."""

    MEASUREMENT_INPUTS_INVALID = "program_measurement_inputs_invalid"
    TARGET_NOT_MAPPED = "program_target_not_mapped"
    CHANNEL_ROLE_INCONSISTENT = "program_channel_role_inconsistent"
    SEGMENT_OUTSIDE_LIMITS = "program_segment_outside_limits"
    CHANNEL_PEAK_OVER_CAP = "program_channel_peak_over_cap"
    OUT_OF_SEGMENT_ENERGY = "program_out_of_segment_energy"
    MANIFEST_PEAK_MISMATCH = "program_manifest_peak_mismatch"
    RENDER_SHAPE_MISMATCH = "program_render_shape_mismatch"
    GATE_NOT_APPLIED = "program_gate_not_applied"
    GRAPH_NOT_PROVEN = "program_graph_not_proven"


class ProgramAdmissionError(ValueError):
    """The program or its admission inputs are structurally invalid."""


@dataclass(frozen=True)
class SegmentAdmission:
    """One non-silence segment's prepared-plan verdict."""

    segment_id: str
    role: str
    channel: int
    band: tuple[float, float]
    effective_peak_dbfs: float
    execution_allowed: bool
    refusals: tuple[str, ...]
    refusal_detail: Mapping[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "segment_id": self.segment_id,
            "role": self.role,
            "channel": self.channel,
            "band_hz": [self.band[0], self.band[1]],
            "effective_peak_dbfs": self.effective_peak_dbfs,
            "execution_allowed": self.execution_allowed,
            "refusals": list(self.refusals),
            "refusal_detail": dict(self.refusal_detail),
        }


@dataclass(frozen=True)
class ChannelFacts:
    """One channel's whole-file attestation, recomputed from the PCM bytes."""

    channel: int
    role: str
    cap_dbfs: float
    session_volume_db: float
    declared_peak_dbfs: float
    true_peak_dbfs: float
    effective_true_peak_dbfs: float
    out_of_segment_rms_dbfs: float
    peak_within_cap: bool
    quiet_out_of_segment: bool
    peak_matches_manifest: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "channel": self.channel,
            "role": self.role,
            "cap_dbfs": self.cap_dbfs,
            "session_volume_db": self.session_volume_db,
            "declared_peak_dbfs": self.declared_peak_dbfs,
            "true_peak_dbfs": self.true_peak_dbfs,
            "effective_true_peak_dbfs": self.effective_true_peak_dbfs,
            "out_of_segment_rms_dbfs": self.out_of_segment_rms_dbfs,
            "peak_within_cap": self.peak_within_cap,
            "quiet_out_of_segment": self.quiet_out_of_segment,
            "peak_matches_manifest": self.peak_matches_manifest,
        }


@dataclass(frozen=True)
class ProgramAdmission:
    """Aggregated admission for one excitation program (N segments + M channels)."""

    stimulus_id: str
    phase: str
    session_volume_db: float
    segments: tuple[SegmentAdmission, ...]
    channels: tuple[ChannelFacts, ...]
    refusals: tuple[ProgramAdmissionRefusal, ...]
    #: The excited target a refusal found ending in its terminal mute:
    #: ``{"target_id", "output_index"}``. None on every other admission.
    muted_output: Mapping[str, Any] | None = None

    @property
    def allowed(self) -> bool:
        return not self.refusals

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": 2,
            "kind": "jts_active_program_admission",
            "stimulus_id": self.stimulus_id,
            "phase": self.phase,
            "session_volume_db": self.session_volume_db,
            "segments": [segment.to_dict() for segment in self.segments],
            "channels": [channel.to_dict() for channel in self.channels],
            "refusals": [reason.value for reason in self.refusals],
            "allowed": self.allowed,
            **({"muted_output": dict(self.muted_output)} if self.muted_output else {}),
        }


def _dbfs(amplitude: float) -> float:
    return 20.0 * math.log10(max(float(amplitude), _DBFS_FLOOR))


def _channel_roles(program: ExcitationProgram) -> dict[int, str]:
    """Map each channel carrying a stimulus to its single role (fail-closed)."""

    roles: dict[int, str] = {}
    for segment in program.stimulus_segments():
        assert segment.channel is not None and segment.role is not None
        existing = roles.setdefault(segment.channel, segment.role)
        if existing != segment.role:
            raise _ChannelRoleInconsistent(segment.channel)
    return roles


class _ChannelRoleInconsistent(Exception):
    def __init__(self, channel: int) -> None:
        super().__init__(f"channel {channel} carries more than one role")
        self.channel = channel


def _driver_segment_peak_dbfs(
    band_hz: tuple[float, float], gain_db: float, duration_s: float, session_volume_db: float,
) -> float:
    """The segment's effective peak at the driver: its rendered amplitude plus
    the session volume. Raises unless it is an increasing sweep of positive
    length at non-positive gain and volume."""
    amplitude = 10.0 ** (float(gain_db) / 20.0)
    volume = float(session_volume_db)
    if (
        not all(math.isfinite(value) for value in (*band_hz, amplitude, duration_s, volume))
        or not 0.0 < band_hz[0] < band_hz[1]
        or not 0.0 < amplitude <= 1.0
        or not duration_s > 0.0
        or volume > 0.0
    ):
        raise ExcitationSafetyPlanError(
            "a driver segment must be an increasing sweep at non-positive gain and volume"
        )
    return 20.0 * math.log10(amplitude) + volume


def _gate_leak_ratio_ceiling(segment: ProgramSegment) -> float:
    """Largest out-of-gate RMS the gate's OWN SHAPE can account for, as a
    fraction of the segment's amplitude.

    Derived, not chosen: the quietest sound the gate may make anywhere is the
    first non-zero sample of its raised-cosine ramp, ``0.5*(1 - cos(pi/fade))``,
    so energy at or above that outside the window cannot be the gate's doing.

    A RATIO, because these programs are composed at the most restrictive driver
    cap — tens of dB down — so an ungated parent sweep leaking at full segment
    amplitude still passes a fixed -60 dBFS residual floor. Against the segment's
    own amplitude an unapplied gate reads about -3 dB versus a bound near -93 dB.

    ``fade == 0`` has no ramp to excuse anything, so only the sample format's
    own quantization step is allowed.
    """
    fade = segment.gate_fade_samples
    if fade <= 0:
        return 2.0 ** -31
    return 0.5 * (1.0 - math.cos(math.pi / float(fade)))


def _gate_leak_refusals(program: ExcitationProgram, pcm) -> list[str]:
    """Verify the RENDERED BYTES obey every gate their metadata claims.

    The second, independent leg of the gate contract. The first
    (:func:`segment_emitted_band_hz`) reads the SCHEDULE, so a renderer that
    silently stopped applying gates would leave the narrow claim intact while
    the full parent sweep reached the driver. Metadata cannot verify itself, so
    this measures the samples. Vacuous by construction for an ungated segment.
    """
    import numpy as np

    refusals: list[str] = []
    for segment in program.stimulus_segments():
        if not segment.is_gated or segment.channel is None:
            continue
        amplitude = 10.0 ** (float(segment.gain_db) / 20.0)
        if not amplitude > 0.0:
            continue
        start = segment.start_sample
        stop = start + segment.n_samples
        if stop > pcm.shape[0]:
            continue  # RENDER_SHAPE_MISMATCH already speaks for this program
        window = np.asarray(pcm[start:stop, segment.channel], dtype=np.float32)
        gate_end = (
            segment.n_samples if segment.gate_end_sample is None
            else segment.gate_end_sample
        )
        outside = np.concatenate(
            (window[: segment.gate_start_sample], window[gate_end:])
        )
        if outside.size == 0:
            continue
        rms = float(np.sqrt(np.mean(np.square(outside), dtype=np.float64)))
        if rms > amplitude * _gate_leak_ratio_ceiling(segment):
            refusals.append(segment.segment_id)
    return refusals


def _out_of_segment_mask(program: ExcitationProgram, channel: int, length: int) -> Any:
    """True where a channel is expected to be silent.

    Scoped to ``known_audible_segments()`` rather than ``stimulus_segments()``:
    the courtesy-tone prelude (#1677) is real audio outside any analyzed
    stimulus window, so it must be excluded here too or every prelude-bearing
    program is refused as if the tone were leaked energy.
    ``_channel_declared_peak_dbfs`` stays scoped to ``stimulus_segments()``.
    """
    import numpy as np

    mask = np.ones(length, dtype=bool)
    for segment in program.known_audible_segments():
        if segment.channel != channel:
            continue
        start = segment.start_sample
        end = min(length, segment.start_sample + segment.n_samples)
        if start < end:
            mask[start:end] = False
    return mask


def _channel_declared_peak_dbfs(program: ExcitationProgram, channel: int) -> float:
    """The manifest's expected true peak for one channel.

    Deliberately scoped to ``stimulus_segments()``, NOT
    ``known_audible_segments()``: the courtesy-tone prelude never exceeds its
    channel's loudest stimulus, so leaving it out keeps MANIFEST_PEAK_MISMATCH
    able to catch a tone rendered louder than intended, instead of the
    expectation rising to match whatever the tone did.
    """
    peaks = [
        float(segment.gain_db)
        for segment in program.stimulus_segments()
        if segment.channel == channel
    ]
    return max(peaks) if peaks else _dbfs(0.0)


def _channel_facts(
    program: ExcitationProgram, pcm: Any, *, channel: int, role: str,
    cap_dbfs: float, session_volume_db: float,
) -> tuple[ChannelFacts, list[ProgramAdmissionRefusal]]:
    import numpy as np

    reasons: list[ProgramAdmissionRefusal] = []
    column = np.asarray(pcm[:, channel], dtype=np.float32)
    true_peak = float(np.max(np.abs(column))) if column.size else 0.0
    true_peak_dbfs = _dbfs(true_peak)
    effective_true_peak_dbfs = true_peak_dbfs + float(session_volume_db)
    mask = _out_of_segment_mask(program, channel, column.size)
    residual = column[mask]
    rms = (
        float(np.sqrt(np.mean(np.square(residual), dtype=np.float64)))
        if residual.size
        else 0.0
    )
    out_of_segment_rms_dbfs = _dbfs(rms)
    declared_peak_dbfs = _channel_declared_peak_dbfs(program, channel)

    peak_within_cap = effective_true_peak_dbfs <= float(cap_dbfs) + 1e-9
    quiet_out_of_segment = (
        out_of_segment_rms_dbfs < OUT_OF_SEGMENT_RMS_FLOOR_DBFS
    )
    peak_matches_manifest = (
        abs(true_peak_dbfs - declared_peak_dbfs) <= CHANNEL_PEAK_TOLERANCE_DB
    )
    facts = ChannelFacts(
        channel=channel,
        role=role,
        cap_dbfs=float(cap_dbfs),
        session_volume_db=float(session_volume_db),
        declared_peak_dbfs=declared_peak_dbfs,
        true_peak_dbfs=true_peak_dbfs,
        effective_true_peak_dbfs=effective_true_peak_dbfs,
        out_of_segment_rms_dbfs=out_of_segment_rms_dbfs,
        peak_within_cap=peak_within_cap,
        quiet_out_of_segment=quiet_out_of_segment,
        peak_matches_manifest=peak_matches_manifest,
    )
    if not peak_within_cap:
        reasons.append(ProgramAdmissionRefusal.CHANNEL_PEAK_OVER_CAP)
    if not quiet_out_of_segment:
        reasons.append(ProgramAdmissionRefusal.OUT_OF_SEGMENT_ENERGY)
    if not peak_matches_manifest:
        reasons.append(ProgramAdmissionRefusal.MANIFEST_PEAK_MISMATCH)
    return facts, reasons


def _evaluate_program(
    program: ExcitationProgram,
    pcm: Any,
    *,
    topology: OutputTopology,
    safety_profile: Mapping[str, Any],
    role_targets: Mapping[str, str],
    session_volume_db: float,
) -> ProgramAdmission:
    refusals: list[ProgramAdmissionRefusal] = []
    segments: list[SegmentAdmission] = []
    channels: list[ChannelFacts] = []

    try:
        channel_roles = _channel_roles(program)
    except _ChannelRoleInconsistent:
        refusals.append(ProgramAdmissionRefusal.CHANNEL_ROLE_INCONSISTENT)
        channel_roles = {}

    # --- per-segment prepared plans -----------------------------------------
    for segment in program.stimulus_segments():
        role = segment.role or ""
        target_fingerprint = role_targets.get(role)
        if not target_fingerprint:
            refusals.append(ProgramAdmissionRefusal.TARGET_NOT_MAPPED)
            segments.append(
                SegmentAdmission(
                    segment_id=segment.segment_id,
                    role=role,
                    channel=int(segment.channel or 0),
                    band=segment_emitted_band_hz(segment),
                    effective_peak_dbfs=float(segment.effective_peak_dbfs),
                    execution_allowed=False,
                    refusals=(ProgramAdmissionRefusal.TARGET_NOT_MAPPED.value,),
                )
            )
            continue
        # The band this segment ACTUALLY emits, gate included. `f1_hz`/`f2_hz` are
        # the PARENT sweep's, which a gated channel keeps so the branches stay
        # sample-identical where both play; judging a gated segment by them refuses
        # a driver for frequencies the gate silences, and vice versa.
        band_hz = segment_emitted_band_hz(segment)
        duration_s = segment.n_samples / PROGRAM_SAMPLE_RATE_HZ
        peak = _driver_segment_peak_dbfs(band_hz, segment.gain_db, duration_s, session_volume_db)
        require_sha256_hex(target_fingerprint, field="target_fingerprint", error=ExcitationSafetyPlanError)
        try:
            # The proven-HP path: a CHECK/MEASURE program's channel routing
            # carries each driver's crossover filter (the tweeter's protective
            # HP included) by construction.
            permitted, cap, duration_limit = driver_excitation_limits(
                topology, safety_profile, target_fingerprint, target_id=role,
            )
        except ExcitationSafetyPlanError as exc:
            reason = _map_safety_plan_error(exc)
            refusals.append(reason)
            segments.append(
                SegmentAdmission(
                    segment_id=segment.segment_id,
                    role=role,
                    channel=int(segment.channel or 0),
                    band=segment_emitted_band_hz(segment),
                    effective_peak_dbfs=float(segment.effective_peak_dbfs),
                    execution_allowed=False,
                    refusals=(reason.value,),
                )
            )
            continue
        failed, detail = excitation_refusals(
            band_hz=band_hz, band_ok=FrequencyBand(*band_hz).is_subset_of(permitted),
            peak_dbfs=peak, duration_s=duration_s,
            permitted_band=permitted, cap_dbfs=cap, duration_limit_s=duration_limit,
        )
        segments.append(SegmentAdmission(
            segment.segment_id, role, int(segment.channel or 0), band_hz, peak,
            not failed, failed, refusal_detail=detail,
        ))
        if failed:
            refusals.append(ProgramAdmissionRefusal.SEGMENT_OUTSIDE_LIMITS)

    # --- per-channel whole-file facts (recomputed from the PCM bytes) --------
    if pcm.ndim != 2 or pcm.shape[1] != program.channels:
        refusals.append(ProgramAdmissionRefusal.RENDER_SHAPE_MISMATCH)
    else:
        # The gate contract's SECOND leg, under the metadata one rather than
        # instead of it: the rendered samples must agree with the schedule's
        # narrow band claim judged above.
        leaked = _gate_leak_refusals(program, pcm)
        if leaked:
            log_event(
                logger,
                "active_speaker.program_admission",
                level=logging.ERROR,
                action="gate_not_applied",
                stimulus_id=program.stimulus_id,
                segments=",".join(leaked),
            )
            refusals.append(ProgramAdmissionRefusal.GATE_NOT_APPLIED)
        for channel in sorted(channel_roles):
            role = channel_roles[channel]
            target_fingerprint = role_targets.get(role)
            if not target_fingerprint:
                continue  # already refused above as TARGET_NOT_MAPPED
            try:
                # Same proven-HP path as the per-segment plans above: this is
                # the whole-file cap the rendered channel's true peak is
                # attested against.
                _band, cap_dbfs = resolve_driver_excitation_ceilings(
                    safety_profile,
                    target_fingerprint,
                    program_admission=True,
                )
            except ExcitationSafetyPlanError as exc:
                refusals.append(_map_safety_plan_error(exc))
                continue
            facts, reasons = _channel_facts(
                program, pcm, channel=channel, role=role, cap_dbfs=cap_dbfs,
                session_volume_db=session_volume_db,
            )
            channels.append(facts)
            refusals.extend(reasons)

    # De-duplicate refusals while preserving first-seen order.
    seen: dict[ProgramAdmissionRefusal, None] = {}
    for reason in refusals:
        seen.setdefault(reason, None)
    unique_refusals = tuple(seen)

    admission = ProgramAdmission(
        stimulus_id=program.stimulus_id,
        phase=program.phase,
        session_volume_db=float(session_volume_db),
        segments=tuple(segments),
        channels=tuple(channels),
        refusals=unique_refusals,
    )
    _log_program_refusal(admission)
    return admission


def _log_program_refusal(admission: ProgramAdmission) -> None:
    if admission.allowed:
        return
    log_event(
        logger, "active_speaker.program_admission", level=logging.WARNING,
        result="refused", stimulus_id=admission.stimulus_id, phase=admission.phase,
        refusals=",".join(reason.value for reason in admission.refusals),
        segment_refusals=",".join(dict.fromkeys(
            code for segment in admission.segments for code in segment.refusals)),
        session_volume_db=admission.session_volume_db,
    )


def _map_safety_plan_error(exc: ExcitationSafetyPlanError) -> ProgramAdmissionRefusal:
    message = str(exc)
    if message == ExcitationSafetyPlanRefusal.TARGET_NOT_CURRENT.value:
        return ProgramAdmissionRefusal.TARGET_NOT_MAPPED
    if message == ExcitationSafetyPlanRefusal.MEASUREMENT_INPUTS_INVALID.value:
        return ProgramAdmissionRefusal.MEASUREMENT_INPUTS_INVALID
    return ProgramAdmissionRefusal.SEGMENT_OUTSIDE_LIMITS


def _validate_program(program: ExcitationProgram) -> None:
    if not isinstance(program, ExcitationProgram):
        raise ProgramAdmissionError("program must be an ExcitationProgram")
    if program.phase not in {PROGRAM_PHASE_CHECK, PROGRAM_PHASE_MEASURE}:
        raise ProgramAdmissionError(
            "driver admission requires CHECK/MEASURE; summed VERIFY requires "
            "readmit_summed_program_from_wav and a protected graph"
        )


def readmit_program_from_wav(
    program: ExcitationProgram,
    wav: str | Path | BinaryIO,
    *,
    topology: OutputTopology,
    safety_profile: Mapping[str, Any],
    role_targets: Mapping[str, str],
    session_volume_db: float,
    side: str = "",
    graph_yaml: str = "",
) -> ProgramAdmission:
    """Re-admit a program from its rendered WAV bytes (a path or a binary stream).

    The play-time gate: reads the actual WAV, not the in-memory program, and
    re-runs the whole evaluation, so tampered bytes are caught before playback.
    A shape/rate/channel mismatch refuses fail-closed. A take that plays one
    ``side`` is judged with that side's outputs' own numbers, and ``graph_yaml``
    must route exactly those outputs (ADR-0482).
    """
    _validate_program(program)
    pcm = _read_program_pcm(program, wav)
    if pcm is None:
        return _refused_program(program, session_volume_db, ProgramAdmissionRefusal.RENDER_SHAPE_MISMATCH)
    if side:
        on_side = {measurement_target_id(target["role"], target.get("output_variant") or "primary"): target
                   for target in active_driver_targets(topology, side)}
        role_targets = {target_id: target["target_fingerprint"] for target_id, target in on_side.items()}
        judged = {on_side[segment.role]["output_index"] for segment in program.stimulus_segments()
                  if segment.role in on_side}
        if _routed_outputs(graph_yaml) != judged:
            return _refused_program(program, session_volume_db, ProgramAdmissionRefusal.GRAPH_NOT_PROVEN)
    return _evaluate_program(
        program, pcm, topology=topology, safety_profile=safety_profile,
        role_targets=role_targets, session_volume_db=session_volume_db,
    )


def _routed_outputs(graph_yaml: str) -> set[int]:
    """The outputs a graph's split mixer feeds a source; none for a graph that does not parse."""
    return {entry["dest"] for entry in _split_entries(yaml.safe_load(graph_yaml or "{}") or {}) if entry.get("sources")}


def _split_entries(payload: Mapping[str, Any]) -> list[Any]:
    return [entry for name, mixer in (payload.get("mixers") or {}).items() if name.startswith(ACTIVE_SPLIT_MIXER_PREFIX)
            for entry in mixer.get("mapping") or ()]


def _read_program_pcm(program: ExcitationProgram, wav: str | Path | BinaryIO) -> Any:
    import numpy as np
    from scipy.io import wavfile

    rate, data = wavfile.read(wav)
    if data.ndim == 1:
        data = data.reshape(-1, 1)
    if (
        int(rate) != program.sample_rate_hz
        or data.shape != (program.total_samples, program.channels)
        or data.dtype != np.int16
    ):
        return None
    return data.astype(np.float32) / np.float32(32767.0)


def _terminal_mute_names(output_index: int) -> tuple[str, ...]:
    """The mute filter names an emitter can end ``output_index`` with."""
    return (output_rear_pending_mute_name(output_index),
            output_commission_mute_name(output_index))


def _summed_take_parks(payload: Mapping[str, Any], view: Any, output_index: int) -> bool:
    """Whether a summed take's graph parks ``output_index``, as a branch take parks a
    target it does not name: its split feeds that output no source, and the output
    ends in its terminal mute, so no excitation reaches it (#6113)."""
    entries = [entry for entry in _split_entries(payload) if entry.get("dest") == output_index]
    return (len(entries) == 1 and not entries[0].get("mute", False) and not entries[0].get("sources")
            and any(output_terminally_muted(payload, view, output_index, mute_name=name,
                                            mute_gain_db=STARTUP_MUTE_GAIN_DB)
                    for name in _terminal_mute_names(output_index)))


def _refused_program(
    program: ExcitationProgram, session_volume_db: float,
    reason: ProgramAdmissionRefusal, *, muted_output: Mapping[str, Any] | None = None,
) -> ProgramAdmission:
    log_event(
        logger, "active_speaker.program_admission", level=logging.WARNING,
        result="refused", stimulus_id=program.stimulus_id, phase=program.phase,
        refusals=reason.value,
    )
    return ProgramAdmission(
        program.stimulus_id, program.phase, session_volume_db, (), (), (reason,), muted_output,
    )


def readmit_summed_program_from_wav(
    program: ExcitationProgram,
    wav: str | Path | BinaryIO,
    *,
    graph_yaml: str,
    topology: OutputTopology,
    safety_profile: Mapping[str, Any],
    role_targets: Mapping[str, str],
    session_volume_db: float,
    graph_evidence: Mapping[str, Any] | None = None,
    side: str = "",
) -> ProgramAdmission:
    """Admit a mono summed artifact through its complete protected tuning graph.

    The runtime contract re-proves branch boost compensation and routing. A
    declared high-pass must cover a segment below a high-frequency driver's
    floor; its full emitted band stays in evidence. The caller must prove
    this exact graph live while holding the DSP writer lock through playback.
    A branch take that plays one ``side`` judges that side's outputs, and every
    other output must carry no source (ADR-0482).
    """
    branches = isinstance(program, ExcitationProgram) and is_branch_program(program)
    if not branches and (
        not isinstance(program, ExcitationProgram)
        or program.phase != PROGRAM_PHASE_VERIFY or program.channels != 1
        or not program.stimulus_segments()
        or any(
            segment.channel != 0 or segment.kind not in (KIND_PILOT, KIND_SUMMED_SWEEP)
            or segment.role not in (None, "summed")
            for segment in program.stimulus_segments()
        )
    ):
        raise ProgramAdmissionError("summed admission requires a mono VERIFY program")
    if not math.isfinite(session_volume_db) or session_volume_db > 0:
        raise ProgramAdmissionError("summed admission requires a non-positive finite volume")
    try:
        require_driver_measurement_inputs(safety_profile)
    except ExcitationSafetyPlanError:
        return _refused_program(program, session_volume_db, ProgramAdmissionRefusal.MEASUREMENT_INPUTS_INVALID)
    physical = {target["target_fingerprint"]: target for target in active_driver_targets(topology)}
    keys = {fingerprint: measurement_target_id(target["role"], target.get("output_variant") or "primary")
            for fingerprint, target in physical.items()}
    # ``role_targets`` names one output of each role; a speaker with two sides has
    # two outputs per key, and each is judged on its own fingerprint (ADR-0478).
    if not role_targets or not set(keys.values()) <= set(role_targets) or any(
        keys.get(fingerprint) != target_id for target_id, fingerprint in role_targets.items()
    ):
        return _refused_program(program, session_volume_db, ProgramAdmissionRefusal.TARGET_NOT_MAPPED)
    shared = list(keys.values())
    outputs = [(target_id, fingerprint, target["target_id"] if shared.count(target_id) > 1 else target_id)
               for target_id in role_targets for fingerprint, target in physical.items()
               if keys[fingerprint] == target_id]
    # A branch identity is a measurement target id, exactly as the emitting
    # mixer keys its sources. A target the take does not name is parked: its
    # dest carries no source at all, which is silence.
    channels: dict[str, int | None] = {
        target_id: None for target_id in role_targets
    } if branches else {}
    channels.update({segment.role: segment.channel for segment in program.stimulus_segments()
                     if segment.role in channels})
    excited = frozenset(
        target_id for target_id, channel in channels.items() if channel is not None
    )

    playing = side_outputs(topology, side)

    def parked(fingerprint: str) -> bool:
        return (channels.get(keys[fingerprint]) is None
                or playing is not None and physical[fingerprint]["output_index"] not in playing)

    if side and not excited <= {keys[fingerprint] for fingerprint in physical if not parked(fingerprint)}:
        return _refused_program(program, session_volume_db, ProgramAdmissionRefusal.TARGET_NOT_MAPPED)
    graph = prove_desired_graph(
        topology, graph_yaml, snapshot=graph_evidence or {},
        # This take's own targets, in memory: a rear it excites on its own
        # program channel cannot be muted, so the door proves the role chain
        # at that index instead of the mute.
        excited_target_ids=excited,
    )
    if not desired_graph_approved(graph):
        log_event(logger, "active_speaker.program_graph_refused", level=logging.WARNING,
                  stimulus_id=program.stimulus_id, classification=graph.classification,
                  issues=graph.issues)
        return _refused_program(program, session_volume_db, ProgramAdmissionRefusal.GRAPH_NOT_PROVEN)
    payload = yaml.safe_load(graph_yaml)
    view = view_from_yaml_dict(payload)
    pcm = _read_program_pcm(program, wav)
    if pcm is None:
        return _refused_program(program, session_volume_db, ProgramAdmissionRefusal.RENDER_SHAPE_MISMATCH)
    if branches:
        mapping = [entry for name, mixer in payload["mixers"].items()
                   if name.startswith(ACTIVE_SPLIT_MIXER_PREFIX) for entry in mixer["mapping"]]
        if {channel for channel in channels.values() if channel is not None} != {0, 1}:
            return _refused_program(program, session_volume_db, ProgramAdmissionRefusal.TARGET_NOT_MAPPED)
        for target_id, fingerprint, _label in outputs:
            entries = [entry for entry in mapping if entry["dest"] == physical[fingerprint]["output_index"]]
            if len(entries) != 1 or entries[0].get("mute", False):
                return _refused_program(program, session_volume_db, ProgramAdmissionRefusal.GRAPH_NOT_PROVEN)
            sources = entries[0]["sources"] or []
            if parked(fingerprint):
                if sources:
                    return _refused_program(program, session_volume_db, ProgramAdmissionRefusal.GRAPH_NOT_PROVEN)
                continue
            if len(sources) != 1:
                return _refused_program(program, session_volume_db, ProgramAdmissionRefusal.GRAPH_NOT_PROVEN)
            source = sources[0]
            if source["channel"] != channels[target_id] or source["gain"] != 0 or source.get("inverted", False) or source.get("mute", False):
                return _refused_program(program, session_volume_db, ProgramAdmissionRefusal.GRAPH_NOT_PROVEN)
    input_caps: list[float] = []
    bass_channels = set(graph.details.get("bass_output_channels", ()))
    descriptor = graph.details.get("bass_extension")
    bass_boost_db = dynamic_bass_gain_reserve_db(DynamicBassDescriptor(**descriptor)) if descriptor else 0.0
    segments: list[SegmentAdmission] = []
    refusals: list[ProgramAdmissionRefusal] = []
    declared = {target["target_fingerprint"]: target for target in safety_profile["targets"]}
    # A role's protection chain covers every output of that role, so a cardioid
    # woofer's step is ``channels: [front, rear]`` (ADR-0316). That is the
    # same-role set ``protection_requirement_present`` grades a covering step
    # against; a single output index would read the grouped step as unproven.
    role_outputs: dict[str, frozenset[int]] = {}
    for target in physical.values():
        role_outputs[target["role"]] = role_outputs.get(
            target["role"], frozenset()) | {target["output_index"]}
    for target_id, fingerprint, label in outputs:
        branch_channel = channels.get(target_id) if branches else None
        if branches and parked(fingerprint):
            continue  # parked for this take: no source reaches this output
        if not branches and _summed_take_parks(payload, view, physical[fingerprint]["output_index"]):
            continue
        try:
            band, cap = resolve_driver_excitation_ceilings(
                safety_profile, fingerprint, program_admission=True,
            )
            duration = effective_sweep_duration_limit_s(safety_profile, fingerprint)
        except ExcitationSafetyPlanError as exc:
            return _refused_program(program, session_volume_db, _map_safety_plan_error(exc))
        output = physical[fingerprint]["output_index"]
        same_role_outputs = role_outputs[physical[fingerprint]["role"]]
        # Routed AND terminally muted records silence as if it were a
        # measurement. The take must park such an output, not excite it.
        if any(output_terminally_muted(payload, view, output, mute_name=name,
                                       mute_gain_db=STARTUP_MUTE_GAIN_DB)
               for name in _terminal_mute_names(output)):
            log_event(logger, "active_speaker.program_graph_refused", level=logging.WARNING,
                      stimulus_id=program.stimulus_id, role=label, output_index=output,
                      result="excited_output_muted")
            return _refused_program(program, session_volume_db, ProgramAdmissionRefusal.GRAPH_NOT_PROVEN,
                                    muted_output={"target_id": label, "output_index": output})
        # The bass boost plays in full at every volume (ADR-0359); reserve its lift.
        boost_db = bass_boost_db if output in bass_channels else 0.0
        input_caps.append(cap - boost_db)
        requirements = declared[fingerprint]["required_protection_filters"]
        for requirement in requirements:
            if not protection_requirement_present(
                view, output_index=output, allowed_channels=same_role_outputs, requirement=requirement,
            ):
                log_event(logger, "active_speaker.program_graph_refused", level=logging.WARNING,
                          stimulus_id=program.stimulus_id, role=label, output_index=output,
                          required_protection=requirement)
                return _refused_program(program, session_volume_db, ProgramAdmissionRefusal.GRAPH_NOT_PROVEN)
        for segment in program.stimulus_segments():
            if branches and segment.channel != branch_channel:
                continue
            low, high = segment_emitted_band_hz(segment)
            low_ok = low >= MIN_DRIVER_TEST_FREQUENCY_HZ and (low >= band.lower_hz or any(
                requirement["kind"] == "highpass"
                and requirement["cutoff_hz"] >= band.lower_hz
                for requirement in requirements
            ))
            peak = float(segment.gain_db) + session_volume_db + boost_db
            failed, detail = excitation_refusals(
                band_hz=(low, high), band_ok=low_ok, peak_dbfs=peak,
                duration_s=segment.n_samples / program.sample_rate_hz,
                permitted_band=band, cap_dbfs=cap, duration_limit_s=duration,
            )
            reasons = (ProgramAdmissionRefusal.SEGMENT_OUTSIDE_LIMITS.value, *failed) if failed else ()
            assert segment.channel is not None
            segments.append(SegmentAdmission(
                segment.segment_id, label, segment.channel, (low, high), peak, not failed, reasons,
                refusal_detail=detail,
            ))
            if failed:
                refusals.append(ProgramAdmissionRefusal.SEGMENT_OUTSIDE_LIMITS)
    channel_facts = []
    for channel in range(program.channels):
        facts, channel_refusals = _channel_facts(
            program, pcm, channel=channel, role="summed", cap_dbfs=min(input_caps),
            session_volume_db=session_volume_db,
        )
        channel_facts.append(facts)
        refusals.extend(channel_refusals)
    admission = ProgramAdmission(
        program.stimulus_id, program.phase, session_volume_db,
        tuple(segments), tuple(channel_facts), tuple(dict.fromkeys(refusals)),
    )
    _log_program_refusal(admission)
    return admission
