# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Excitation-program model + composers for the crossover session flow.

Pure data: :class:`ExcitationProgram` stores no PCM; :func:`render_program_pcm`
regenerates it from the schedule. Composers take per-segment digital gains as
input: safety admission lives elsewhere and this module never imports
``jasper.active_speaker``.

Channel routing: CHECK/MEASURE give each driver its own channel; VERIFY is mono
through the applied production graph.

Courtesy-tone prelude ordering (issues #1677, #1810, #1812): nothing audible
may precede the first beep; only the settle plus the pre-pilot ambient window
may follow it. ``KIND_COURTESY_TONE`` stays out of ``STIMULUS_KINDS`` so
``program_analysis`` never correlates or deconvolves against it, but joins
``KNOWN_AUDIBLE_KINDS`` since it is real audible content.
"""
from __future__ import annotations

import logging
import math
import re
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any, Mapping, Sequence

from jasper.audio_measurement.stimulus.excitation import AUTOMATIC_MEASUREMENT_STIMULUS_PEAK_DBFS, SWEEPS_PER_TAKE
from jasper.audio_measurement.stimulus.frequency_band import AUDIO_BAND_TOP_HZ, FrequencyBand
from jasper.audio_measurement.stimulus.sweep import (
    SweepMeta, phase_closing_duration_s, synchronized_sweep_metadata, synchronized_swept_sine,
)
from jasper.platform.biquad import RESPONSE_SAMPLE_RATE_HZ as PROGRAM_SAMPLE_RATE_HZ
from jasper.platform.json_fields import json_fingerprint
from jasper.platform.log_event import log_event

logger = logging.getLogger(__name__)

PROGRAM_SCHEMA_VERSION = 3
PROGRAM_KIND = "jts_excitation_program"

# String VALUES match active_speaker.plan.phases's PHASE_* family; NAMES stay disjoint from it.
PROGRAM_PHASE_CHECK = "check"
PROGRAM_PHASE_MEASURE = "measure"
PROGRAM_PHASE_VERIFY = "verify"
PROGRAM_PHASES = frozenset(
    {PROGRAM_PHASE_CHECK, PROGRAM_PHASE_MEASURE, PROGRAM_PHASE_VERIFY}
)

KIND_SILENCE = "silence"
KIND_PILOT = "pilot"
KIND_SWEEP = "sweep"
KIND_SUMMED_SWEEP = "summed_sweep"
STIMULUS_KINDS = frozenset({KIND_PILOT, KIND_SWEEP, KIND_SUMMED_SWEEP})
KIND_COURTESY_TONE = "courtesy_tone"
# Segments capture.admission's energy check must expect as non-silent.
KNOWN_AUDIBLE_KINDS = STIMULUS_KINDS | frozenset({KIND_COURTESY_TONE})

# Looked up by program_analysis for the pilot SNR guard.
AMBIENT_SEGMENT_ID = "ambient"

# [150 Hz, 23 kHz]; the upper edge equals declaration.sweep_bounds.MAX_DRIVER_TEST_FREQUENCY_HZ
# (#1668).
MEASURE_SWEEP_F_LO_HZ = 150.0
MEASURE_SWEEP_F_HI_HZ = 23_000.0
MEASURE_SWEEP_BAND_HZ = (MEASURE_SWEEP_F_LO_HZ, MEASURE_SWEEP_F_HI_HZ)

# --- a driver's level probe (ADR-0365) ---
#: Every probe segment is named from here; see is_level_probe.
LEVEL_PROBE_SEGMENT_PREFIX = "level_probe_"
#: A probe's first burst is about this long.
LEVEL_PROBE_BURST_S = 0.5
#: Each next burst is at least this much longer, in whole cycles at the band's floor.
LEVEL_PROBE_GROWTH_S = 0.125

# A segment's digital peak when its caller states no gain, dBFS.
BASE_STIMULUS_PEAK_DBFS = AUTOMATIC_MEASUREMENT_STIMULUS_PEAK_DBFS

# Finite floor recorded as a silence segment's peak (JSON is nan/inf-free).
SILENCE_PEAK_DBFS = -120.0

DEFAULT_CHECK_AMBIENT_S = 12.0
DEFAULT_PILOT_DURATION_S = 0.8
DEFAULT_PILOT_GAP_S = 0.5
# 10 dB apart, for the behavioral linearity check.
DEFAULT_PILOT_LEVELS_DB = (-10.0, 0.0)

# Pre-pilot ambient silence (#1810): 1 s gives a stable RMS estimate at the lowest pilot
# edge (150-200 Hz). More transient-sensitive than CHECK's 12 s, accepted since the failure
# mode is a retryable false negative and jts3 measured ~26-30 dB margin over the floor.
PILOT_AMBIENT_WINDOW_S = 1.0

DEFAULT_MEASURE_GUARD_S = 2.0
DEFAULT_WOOFER_SWEEP_S = 4.0
DEFAULT_TWEETER_SWEEP_S = 3.0
DEFAULT_MEASURE_TAIL_S = 0.5

# MESM inter-sweep gap rule, see mesm_gap_samples.
DEFAULT_IR_TAIL_S = 0.5
MESM_MAX_HARMONIC_ORDER = 3
MESM_GAP_FLOOR_S = 1.0

DEFAULT_VERIFY_GUARD_S = 1.5
DEFAULT_VERIFY_SWEEP_S = 6.0
DEFAULT_VERIFY_TAIL_S = 0.5
VERIFY_F_LO_HZ = 150.0
VERIFY_F_HI_HZ = AUDIO_BAND_TOP_HZ

# Leading VERIFY pilot's OWN band, below the crossover notch: a 200-800 Hz PROVISIONAL flat
# region, clamped to fc/VERIFY_PILOT_FC_CLEARANCE_RATIO, falling back to [fc/8, fc/4].
VERIFY_PILOT_F_LO_HZ = 200.0
VERIFY_PILOT_F_HI_HZ = 800.0
VERIFY_PILOT_FC_CLEARANCE_RATIO = 2.5

# Courtesy-tone prelude (#1677).
COURTESY_TONE_BEEP_COUNT = 3
COURTESY_TONE_BEEP_HZ = 1000.0
COURTESY_TONE_BEEP_DURATION_S = 0.12
COURTESY_TONE_BEEP_GAP_S = 0.12
COURTESY_TONE_TRAILING_SILENCE_S = 3.0  # "~3 s to go quiet" (owner spec).
COURTESY_TONE_MARGIN_DB = 6.0
COURTESY_GAP_SEGMENT_ID = "courtesy_gap"


@dataclass(frozen=True)
class RoleBand:
    """One driver's routing + declared band, the composer's per-driver input.

    ``channel`` is the program-WAV channel. ``band`` is intersected with the
    phase's swept window at compose time.
    """

    role: str
    channel: int
    band: FrequencyBand

    def __post_init__(self) -> None:
        if not isinstance(self.role, str) or not self.role:
            raise ValueError("role must be a non-empty string")
        if type(self.channel) is not int or self.channel < 0:
            raise ValueError("channel must be a non-negative integer")
        if not isinstance(self.band, FrequencyBand):
            raise ValueError("band must be a FrequencyBand")


@dataclass(frozen=True)
class ProgramSegment:
    """One scheduled stimulus (or silence) inside an excitation program.

    A silence segment carries ``role``/``channel``/``f*_hz`` as ``None``.
    ``effective_peak_dbfs`` is ``gain_db + downstream_gain_db``, the
    admission input.
    """

    segment_id: str
    kind: str
    role: str | None
    channel: int | None
    start_sample: int
    n_samples: int
    f1_hz: float | None
    f2_hz: float | None
    gain_db: float
    effective_peak_dbfs: float

    def __post_init__(self) -> None:
        if self.kind not in (KNOWN_AUDIBLE_KINDS | {KIND_SILENCE}):
            raise ValueError(f"unknown segment kind: {self.kind!r}")
        if type(self.start_sample) is not int or self.start_sample < 0:
            raise ValueError("start_sample must be a non-negative integer")
        if type(self.n_samples) is not int or self.n_samples <= 0:
            raise ValueError("n_samples must be a positive integer")
        is_stimulus = self.kind in STIMULUS_KINDS
        if is_stimulus and (self.f1_hz is None or self.f2_hz is None):
            raise ValueError("a stimulus segment must carry f1_hz and f2_hz")
        if is_stimulus and self.channel is None:
            raise ValueError("a stimulus segment must carry a channel")

    def to_dict(self) -> dict[str, Any]:
        return {
            "segment_id": self.segment_id,
            "kind": self.kind,
            "role": self.role,
            "channel": self.channel,
            "start_sample": self.start_sample,
            "n_samples": self.n_samples,
            "f1_hz": self.f1_hz,
            "f2_hz": self.f2_hz,
            "gain_db": self.gain_db,
            "effective_peak_dbfs": self.effective_peak_dbfs,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "ProgramSegment":
        required = {
            "segment_id", "kind", "role", "channel", "start_sample",
            "n_samples", "f1_hz", "f2_hz", "gain_db", "effective_peak_dbfs",
        }
        if not isinstance(value, Mapping) or set(value) != required:
            raise ValueError("program segment schema is invalid")
        channel = value["channel"]
        return cls(
            segment_id=str(value["segment_id"]),
            kind=str(value["kind"]),
            role=None if value["role"] is None else str(value["role"]),
            channel=None if channel is None else int(channel),
            start_sample=int(value["start_sample"]),
            n_samples=int(value["n_samples"]),
            f1_hz=None if value["f1_hz"] is None else float(value["f1_hz"]),
            f2_hz=None if value["f2_hz"] is None else float(value["f2_hz"]),
            gain_db=float(value["gain_db"]),
            effective_peak_dbfs=float(value["effective_peak_dbfs"]),
        )


@dataclass(frozen=True)
class ExcitationProgram:
    """A pure-data schedule of stimuli the session plays as one stream.

    ``stimulus_id`` hashes the schedule but not ``effective_peak_dbfs``: the
    fader is not the stimulus (#5012).
    """

    stimulus_id: str
    phase: str
    sample_rate_hz: int
    channels: int
    segments: tuple[ProgramSegment, ...]
    total_samples: int

    def __post_init__(self) -> None:
        if self.phase not in PROGRAM_PHASES:
            raise ValueError(f"unknown phase: {self.phase!r}")
        if self.sample_rate_hz <= 0:
            raise ValueError("sample_rate_hz must be positive")
        if self.channels <= 0:
            raise ValueError("channels must be positive")
        if not self.segments:
            raise ValueError("a program must have at least one segment")
        for seg in self.segments:
            if seg.channel is not None and not 0 <= seg.channel < self.channels:
                raise ValueError(
                    f"segment {seg.segment_id!r} channel {seg.channel} out of "
                    f"range for {self.channels} channels"
                )
            if seg.start_sample + seg.n_samples > self.total_samples:
                raise ValueError(
                    f"segment {seg.segment_id!r} overruns total_samples"
                )
        expected = _stimulus_id(
            self.phase, self.sample_rate_hz, self.channels,
            self.segments, self.total_samples,
        )
        if self.stimulus_id != expected:
            raise ValueError("stimulus_id does not match the schedule content")

    def segment(self, segment_id: str) -> ProgramSegment:
        for seg in self.segments:
            if seg.segment_id == segment_id:
                return seg
        raise KeyError(segment_id)

    def stimulus_segments(self) -> tuple[ProgramSegment, ...]:
        return tuple(s for s in self.segments if s.kind in STIMULUS_KINDS)

    def known_audible_segments(self) -> tuple[ProgramSegment, ...]:
        return tuple(s for s in self.segments if s.kind in KNOWN_AUDIBLE_KINDS)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": PROGRAM_SCHEMA_VERSION,
            "kind": PROGRAM_KIND,
            "stimulus_id": self.stimulus_id,
            "phase": self.phase,
            "sample_rate_hz": self.sample_rate_hz,
            "channels": self.channels,
            "segments": [s.to_dict() for s in self.segments],
            "total_samples": self.total_samples,
        }

    @classmethod
    def from_dict(cls, value: Mapping[str, Any]) -> "ExcitationProgram":
        required = {
            "schema_version", "kind", "stimulus_id", "phase", "sample_rate_hz",
            "channels", "segments", "total_samples",
        }
        if not isinstance(value, Mapping) or set(value) != required:
            raise ValueError("excitation program schema is invalid")
        if value["schema_version"] != PROGRAM_SCHEMA_VERSION:
            raise ValueError("unsupported program schema version")
        if value["kind"] != PROGRAM_KIND:
            raise ValueError("artifact is not an excitation program")
        segments = tuple(
            ProgramSegment.from_dict(s) for s in value["segments"]
        )
        program = cls(
            stimulus_id=str(value["stimulus_id"]),
            phase=str(value["phase"]),
            sample_rate_hz=int(value["sample_rate_hz"]),
            channels=int(value["channels"]),
            segments=segments,
            total_samples=int(value["total_samples"]),
        )
        # The id leaves effective_peak_dbfs out (#5012), so it holds the audible
        # segments to one downstream gain; 1e-9 dB absorbs float noise only.
        audible = program.known_audible_segments()
        fader_db = audible[0].effective_peak_dbfs - audible[0].gain_db if audible else 0.0
        if any(not math.isclose(s.effective_peak_dbfs, s.gain_db + fader_db, rel_tol=0.0, abs_tol=1e-9)
               for s in audible):
            raise ValueError("segment peaks do not share one downstream gain")
        return program


def _canonical_segment(seg: ProgramSegment) -> dict[str, Any]:
    return {key: value for key, value in seg.to_dict().items() if key != "effective_peak_dbfs"}


def _unannounced(program: Mapping[str, Any]) -> Mapping[str, Any]:
    """A program document as it plays without the courtesy prelude that
    announces its run: the segments after the prelude start where it did."""
    segments = program.get("segments") or ()
    prelude = [s for s in segments if s["kind"] == KIND_COURTESY_TONE or s["segment_id"] == COURTESY_GAP_SEGMENT_ID]
    if not prelude:
        return program
    at = min(s["start_sample"] for s in prelude)
    length = max(s["start_sample"] + s["n_samples"] for s in prelude) - at
    return {**program, "total_samples": program["total_samples"] - length,
            "segments": [{**s, "start_sample": s["start_sample"] - length} if s["start_sample"] > at else s
                         for s in segments if s not in prelude]}


def take_stimulus_id(program: Mapping[str, Any]) -> str | None:
    """The ``stimulus_id`` of the stimulus a take measures: its program's, less
    the courtesy prelude, so the take that announces a run keys and compares
    with the run's other takes (ADR-0417). A document of an older schema names
    none."""
    if "stimulus_id" not in program:
        return None
    stimulus = _unannounced(program)
    if stimulus is program:
        return str(program["stimulus_id"])
    return _stimulus_id(stimulus["phase"], stimulus["sample_rate_hz"], stimulus["channels"],
                        [ProgramSegment.from_dict(s) for s in stimulus["segments"]], stimulus["total_samples"])


def _one_cycle(stimulus: Mapping[str, Any]) -> Mapping[str, Any]:
    """A MEASURE program document as it plays at one sweep per driver: the cycles
    it repeats, from the gap before the first repeat to the last, gone, and the
    segments after them starting where they did."""
    segments = stimulus["segments"]
    later = [index for index, segment in enumerate(segments) if occurrence_index(segment["segment_id"])]
    if stimulus["phase"] != PROGRAM_PHASE_MEASURE or not later:
        return stimulus
    first, last = segments[later[0] - 1], segments[later[-1]]
    length = last["start_sample"] + last["n_samples"] - first["start_sample"]
    return {**stimulus, "total_samples": stimulus["total_samples"] - length,
            "segments": [*segments[:later[0] - 1], *({**segment, "start_sample": segment["start_sample"] - length}
                                                     for segment in segments[later[-1] + 1:])]}


def stimulus_shape_id(program: Mapping[str, Any]) -> str:
    """:func:`take_stimulus_id` with no level in it: each segment without its
    gain. Takes that differ only in how loud they play share it, and so do
    MEASURE takes that differ only in how many sweeps each driver plays (ADR-0435)."""
    stimulus = _one_cycle(_unannounced(program))
    return json_fingerprint({
        **{key: stimulus[key] for key in ("phase", "sample_rate_hz", "channels", "total_samples")},
        "segments": [{key: value for key, value in segment.items() if key not in ("gain_db", "effective_peak_dbfs")}
                     for segment in stimulus["segments"]],
    })


def _stimulus_id(
    phase: str,
    sample_rate_hz: int,
    channels: int,
    segments: Sequence[ProgramSegment],
    total_samples: int,
) -> str:
    payload = {
        "schema_version": PROGRAM_SCHEMA_VERSION,
        "kind": PROGRAM_KIND,
        "phase": phase,
        "sample_rate_hz": sample_rate_hz,
        "channels": channels,
        "segments": [_canonical_segment(s) for s in segments],
        "total_samples": total_samples,
    }
    return json_fingerprint(payload)


def _finalize(
    phase: str, channels: int, segments: Sequence[ProgramSegment], total: int
) -> ExcitationProgram:
    seg_tuple = tuple(segments)
    stimulus_id = _stimulus_id(
        phase, PROGRAM_SAMPLE_RATE_HZ, channels, seg_tuple, total
    )
    return ExcitationProgram(
        stimulus_id=stimulus_id,
        phase=phase,
        sample_rate_hz=PROGRAM_SAMPLE_RATE_HZ,
        channels=channels,
        segments=seg_tuple,
        total_samples=total,
    )


def _seconds_to_samples(seconds: float, sample_rate: int) -> int:
    if not (seconds > 0) or not math.isfinite(seconds):
        raise ValueError("duration seconds must be finite and positive")
    return int(round(seconds * sample_rate))


def _intersect_band(band: FrequencyBand, lo_hz: float, hi_hz: float) -> tuple[float, float]:
    f1 = max(float(band.lower_hz), lo_hz)
    f2 = min(float(band.upper_hz), hi_hz)
    if not f1 < f2:
        raise ValueError(
            f"driver band [{band.lower_hz:g},{band.upper_hz:g}] does not "
            f"intersect [{lo_hz:g},{hi_hz:g}]"
        )
    return f1, f2


def _sweep_meta(
    f1_hz: float, f2_hz: float, duration_s: float, gain_db: float
) -> SweepMeta:
    """``gain_db`` becomes the sweep's ``amplitude_dbfs`` and must be non-positive."""
    return synchronized_sweep_metadata(
        f1=f1_hz,
        f2=f2_hz,
        duration_approx_s=duration_s,
        sample_rate=PROGRAM_SAMPLE_RATE_HZ,
        amplitude_dbfs=gain_db,
    )


def _silence(segment_id: str, start: int, n_samples: int) -> ProgramSegment:
    return ProgramSegment(
        segment_id=segment_id,
        kind=KIND_SILENCE,
        role=None,
        channel=None,
        start_sample=start,
        n_samples=n_samples,
        f1_hz=None,
        f2_hz=None,
        gain_db=0.0,
        effective_peak_dbfs=SILENCE_PEAK_DBFS,
    )


class _Schedule:
    """A program's segments, laid one after another."""

    def __init__(self, phase: str, channels: int, downstream_gain_db: float) -> None:
        self.phase = phase
        self.channels = channels
        self.downstream_gain_db = downstream_gain_db
        self.segments: list[ProgramSegment] = []
        self.cursor = 0
        #: Where the courtesy prelude goes in.
        self.prelude_at = 0

    def _add(self, segment: ProgramSegment) -> None:
        self.segments.append(segment)
        self.cursor += segment.n_samples

    def gap(self, segment_id: str, n_samples: int) -> None:
        self._add(_silence(segment_id, self.cursor, n_samples))

    def silence(self, segment_id: str, seconds: float) -> None:
        self.gap(segment_id, _seconds_to_samples(seconds, PROGRAM_SAMPLE_RATE_HZ))

    def stimulus(
        self, segment_id: str, kind: str, role: str | None, channel: int,
        band_hz: tuple[float, float], duration_s: float, gain_db: float,
    ) -> None:
        meta = _sweep_meta(*band_hz, duration_s, gain_db)
        self._add(ProgramSegment(
            segment_id=segment_id,
            kind=kind,
            role=role,
            channel=channel,
            start_sample=self.cursor,
            n_samples=meta.n_samples,
            f1_hz=meta.f1,
            f2_hz=meta.f2,
            gain_db=float(gain_db),
            effective_peak_dbfs=float(gain_db + self.downstream_gain_db),
        ))

    def pilots(
        self, role: str, channel: int, band_hz: tuple[float, float], gains_db: Sequence[float],
        *, duration_s: float, gap_s: float, gap_prefix: str = "pilot_gap",
    ) -> None:
        """A two-level pilot pair, lo then hi, each with its gap. ``gains_db`` are
        absolute digital gains (dBFS, non-positive)."""
        if len(gains_db) != 2:
            raise ValueError("a pilot pair takes exactly two levels")
        for suffix, gain_db in zip(("lo", "hi"), gains_db):
            self.stimulus(f"pilot_{role}_{suffix}", KIND_PILOT, role, channel, band_hz, duration_s, gain_db)
            self.silence(f"{gap_prefix}_{role}_{suffix}", gap_s)

    def guard(self, seconds: float) -> None:
        """The quiet before the first sweep. The courtesy prelude goes before the
        leading pilots, or after the guard of a program that has none."""
        leads = not self.segments
        self.silence("guard", seconds)
        if leads:
            self.prelude_at = self.cursor

    def finish(self, *, courtesy_prelude: bool = False) -> ExcitationProgram:
        if courtesy_prelude:
            self._insert_courtesy_prelude()
        return _finalize(self.phase, self.channels, self.segments, self.cursor)

    def _insert_courtesy_prelude(self) -> None:
        """One tone segment per channel that plays, its gain derived from that
        channel's own loudest scheduled stimulus."""
        at, tone_n = self.prelude_at, _courtesy_tone_n_samples()
        tones = []
        for channel in range(self.channels):
            gains = [seg.gain_db for seg in self.segments if seg.kind in STIMULUS_KINDS and seg.channel == channel]
            if not gains:
                continue
            gain_db = courtesy_tone_gain_db(max(gains))
            tones.append(ProgramSegment(
                segment_id=f"courtesy_tone_ch{channel}",
                kind=KIND_COURTESY_TONE,
                role=None,
                channel=channel,
                start_sample=at,
                n_samples=tone_n,
                f1_hz=COURTESY_TONE_BEEP_HZ,
                f2_hz=COURTESY_TONE_BEEP_HZ,
                gain_db=gain_db,
                effective_peak_dbfs=gain_db + self.downstream_gain_db,
            ))
        gap_n = _seconds_to_samples(COURTESY_TONE_TRAILING_SILENCE_S, PROGRAM_SAMPLE_RATE_HZ)
        prelude_n = tone_n + gap_n
        self.segments = [
            *(seg for seg in self.segments if seg.start_sample < at),
            *tones,
            _silence(COURTESY_GAP_SEGMENT_ID, at + tone_n, gap_n),
            *(replace(seg, start_sample=seg.start_sample + prelude_n)
              for seg in self.segments if seg.start_sample >= at),
        ]
        self.cursor += prelude_n


def _validate_roles(roles_bands: Sequence[RoleBand]) -> tuple[RoleBand, ...]:
    roles = tuple(roles_bands)
    if not roles:
        raise ValueError("roles_bands must be non-empty")
    channels = [rb.channel for rb in roles]
    if len(set(channels)) != len(channels):
        raise ValueError("each driver must own a distinct program channel")
    if len({rb.role for rb in roles}) != len(roles):
        raise ValueError("driver roles must be distinct")
    return roles


def mesm_gap_samples(
    preceding: SweepMeta,
    *,
    ir_tail_s: float = DEFAULT_IR_TAIL_S,
    max_harmonic_order: int = MESM_MAX_HARMONIC_ORDER,
    floor_s: float = MESM_GAP_FLOOR_S,
    sample_rate: int = PROGRAM_SAMPLE_RATE_HZ,
) -> int:
    """Inter-sweep gap that satisfies the MESM constraint for ``preceding``:
    clears both the IR/reverb tail and the harmonic pre-ring."""
    if max_harmonic_order < 2:
        raise ValueError("max_harmonic_order must be at least 2")
    if not (ir_tail_s >= 0) or not math.isfinite(ir_tail_s):
        raise ValueError("ir_tail_s must be finite and non-negative")
    pre_ring_s = float(preceding.L) * math.log(max_harmonic_order)
    gap_s = max(floor_s, ir_tail_s + pre_ring_s)
    return _seconds_to_samples(gap_s, sample_rate)


def courtesy_tone_gain_db(
    reference_gain_db: float, *, margin_db: float = COURTESY_TONE_MARGIN_DB,
) -> float:
    """Clamped so the tone never exceeds ``reference_gain_db`` and is never positive."""
    return min(reference_gain_db - margin_db, reference_gain_db, 0.0)


def _courtesy_tone_n_samples() -> int:
    """Beeps plus inter-beep gaps, without the trailing silence."""
    beep_n = _seconds_to_samples(COURTESY_TONE_BEEP_DURATION_S, PROGRAM_SAMPLE_RATE_HZ)
    gap_n = _seconds_to_samples(COURTESY_TONE_BEEP_GAP_S, PROGRAM_SAMPLE_RATE_HZ)
    return COURTESY_TONE_BEEP_COUNT * beep_n + (COURTESY_TONE_BEEP_COUNT - 1) * gap_n


def _courtesy_tone_burst(gain_db: float):
    import numpy as np

    sr = PROGRAM_SAMPLE_RATE_HZ
    beep_n = _seconds_to_samples(COURTESY_TONE_BEEP_DURATION_S, sr)
    gap_n = _seconds_to_samples(COURTESY_TONE_BEEP_GAP_S, sr)
    amp = 10.0 ** (gain_db / 20.0)
    t = np.arange(beep_n, dtype=np.float64) / sr
    beep = (amp * np.sin(2.0 * np.pi * COURTESY_TONE_BEEP_HZ * t)).astype(np.float32)
    # Quadratic power-ramp fade in/out per beep — avoids a hard-edge click.
    fade_n = min(max(8, int(0.005 * sr)), beep_n // 2)
    if fade_n > 0:
        fade_in = (np.linspace(0.0, 1.0, fade_n, dtype=np.float64) ** 2).astype(np.float32)
        beep[:fade_n] *= fade_in
        beep[-fade_n:] *= fade_in[::-1]
    gap = np.zeros(gap_n, dtype=np.float32)
    parts = []
    for i in range(COURTESY_TONE_BEEP_COUNT):
        parts.append(beep)
        if i < COURTESY_TONE_BEEP_COUNT - 1:
            parts.append(gap)
    return np.concatenate(parts)


def courtesy_tone_stimulus(segment: ProgramSegment):
    if segment.kind != KIND_COURTESY_TONE:
        raise ValueError(
            "courtesy_tone_stimulus is only defined for courtesy-tone segments"
        )
    tone = _courtesy_tone_burst(segment.gain_db)
    if tone.size != segment.n_samples:
        raise ValueError(
            f"segment {segment.segment_id!r} courtesy-tone reconstruction "
            f"produced {tone.size} samples, schedule says {segment.n_samples}"
        )
    return tone


def build_check_program(
    roles_bands: Sequence[RoleBand],
    *,
    ambient_s: float = DEFAULT_CHECK_AMBIENT_S,
    pilot_levels_db: tuple[float, float] = DEFAULT_PILOT_LEVELS_DB,
    pilot_duration_s: float = DEFAULT_PILOT_DURATION_S,
    pilot_gap_s: float = DEFAULT_PILOT_GAP_S,
    base_peak_dbfs: float = BASE_STIMULUS_PEAK_DBFS,
    downstream_gain_db: float = 0.0,
    role_base_peak_dbfs: Mapping[str, float] | None = None,
    courtesy_prelude: bool = False,
) -> ExcitationProgram:
    """Compose the CHECK program: ambient silence + per-driver pilots.

    Leading silence is the session ambient measurement. Then, per driver,
    two band-limited pilot ESS chirps at ``pilot_levels_db`` (RELATIVE
    offsets: pilot digital gain = ``base_peak_dbfs + level``).
    """
    roles = _validate_roles(roles_bands)
    schedule = _Schedule(PROGRAM_PHASE_CHECK, 1 + max(rb.channel for rb in roles), downstream_gain_db)
    schedule.silence(AMBIENT_SEGMENT_ID, ambient_s)
    # The ambient window is silent, so it may sit between the beeps and the pilots.
    schedule.prelude_at = schedule.cursor
    for rb in roles:
        base = (role_base_peak_dbfs or {}).get(rb.role, base_peak_dbfs)
        schedule.pilots(
            rb.role, rb.channel, _intersect_band(rb.band, *MEASURE_SWEEP_BAND_HZ),
            [base + level for level in pilot_levels_db],
            duration_s=pilot_duration_s, gap_s=pilot_gap_s, gap_prefix="gap",
        )
    return schedule.finish(courtesy_prelude=courtesy_prelude)


def _occurrence_suffix(index: int) -> str:
    if index <= 0:
        return ""
    if index == 1:
        return "_rep"
    return f"_rep{index}"


_OCCURRENCE_SUFFIX_RE = re.compile(r"_rep(\d*)$")


def occurrence_index(segment_id: str) -> int:
    """The 0-based occurrence a MEASURE segment id names, :func:`_occurrence_suffix`
    read back."""
    match = _OCCURRENCE_SUFFIX_RE.search(segment_id)
    return 0 if match is None else int(match.group(1) or 1)


def build_measure_program(
    gain_plan: Mapping[str, float],
    roles_bands: Sequence[RoleBand],
    *,
    repeat_count: int = SWEEPS_PER_TAKE,
    sweep_durations: Mapping[str, float] | None = None,
    sweep_duration_limits_s: Mapping[str, float] | None = None,
    guard_s: float = DEFAULT_MEASURE_GUARD_S,
    tail_s: float = DEFAULT_MEASURE_TAIL_S,
    ir_tail_s: float = DEFAULT_IR_TAIL_S,
    downstream_gain_db: float = 0.0,
    leading_pilot_gains_db: tuple[float, float] | None = None,
    leading_pilot_role: str | None = None,
    pilot_duration_s: float = DEFAULT_PILOT_DURATION_S,
    pilot_gap_s: float = DEFAULT_PILOT_GAP_S,
    courtesy_prelude: bool = False,
    sweep_band_hz: tuple[float, float] = MEASURE_SWEEP_BAND_HZ,
    gap_s: float | None = None,
    channels: int | None = None,
) -> ExcitationProgram:
    """Compose the MEASURE program: ``repeat_count`` interleaved sweep cycles,
    one sweep per declared driver.

    ``roles_bands[0]`` is the lower driver (``sweep_w``); on a 2-way
    ``roles_bands[1]`` is the upper (``sweep_t``). Repeats beyond a driver's
    first are bit-identical, for the in-capture drift/glitch estimator, and
    named by :func:`_occurrence_suffix`.

    ``gain_plan`` maps role to digital gain (dBFS, non-positive).
    ``sweep_duration_limits_s`` maps role to the longest ONE sweep its safety
    limits allow; a nominal duration can round up past it (150-4000 Hz asked for
    4.0 s realizes 4.00577 s), so this fits the longest phase-closing sweep at or
    below it instead, at ~0.024 dB SNR cost.

    ``sweep_band_hz`` bounds every sweep and pilot inside each role's own
    band. ``gap_s`` replaces the MESM inter-sweep rule (:func:`mesm_gap_samples`)
    for a take that reads no harmonics. ``channels`` widens the program past
    one channel per declared driver; the extra channels stay silent.
    """
    roles = _validate_roles(roles_bands)
    if not 1 <= len(roles) <= 2:
        raise ValueError("MEASURE takes one or two drivers")
    for rb in roles:
        if rb.role not in gain_plan:
            raise ValueError(f"gain_plan is missing role {rb.role!r}")
    if type(repeat_count) is not int or repeat_count < 1:
        raise ValueError("repeat_count must be a positive integer")
    durations = dict(zip((rb.role for rb in roles), (DEFAULT_WOOFER_SWEEP_S, DEFAULT_TWEETER_SWEEP_S)))
    durations.update(sweep_durations or {})
    width = 1 + max(rb.channel for rb in roles)
    if channels is None:
        channels = width
    elif type(channels) is not int or channels < width:
        raise ValueError(f"channels must cover every declared driver's channel, got {channels!r}")

    def _band(rb: RoleBand) -> tuple[float, float]:
        f1, f2 = _intersect_band(rb.band, *sweep_band_hz)
        nyquist_hz = PROGRAM_SAMPLE_RATE_HZ / 2.0
        if not f2 < nyquist_hz:
            raise ValueError(
                f"{rb.role} MEASURE sweep upper edge {f2:g} Hz is not below "
                f"Nyquist ({nyquist_hz:g} Hz at {PROGRAM_SAMPLE_RATE_HZ} Hz "
                "sample rate)"
            )
        return f1, f2

    def _fitted_meta(rb: RoleBand, f1: float, f2: float) -> SweepMeta:
        """This role's sweep, shortened to its duration limit when it overruns;
        the fitted length goes back into ``durations`` for every occurrence."""
        gain_db = gain_plan[rb.role]
        meta = _sweep_meta(f1, f2, durations[rb.role], gain_db)
        limit = (
            None if sweep_duration_limits_s is None
            else sweep_duration_limits_s.get(rb.role)
        )
        if limit is None or meta.duration_s <= float(limit):
            return meta
        try:
            fitted_s = phase_closing_duration_s(
                f1, f2, at_or_below_s=float(limit),
                sample_rate=PROGRAM_SAMPLE_RATE_HZ,
            )
        except ValueError as exc:
            raise ValueError(
                f"{rb.role} MEASURE sweep over [{f1:g},{f2:g}] Hz cannot close "
                f"its phase within its {float(limit):g} s duration limit"
            ) from exc
        fitted = _sweep_meta(f1, f2, fitted_s, gain_db)
        durations[rb.role] = fitted.duration_s
        log_event(
            logger,
            "measure_program.sweep_fitted",
            role=rb.role,
            sweep_fitted_s=round(fitted.duration_s, 6),
            sweep_nominal_s=round(meta.duration_s, 6),
            limit_s=round(float(limit), 6),
        )
        return fitted

    def _gap_n(meta: SweepMeta) -> int:
        if gap_s is None:
            return mesm_gap_samples(meta, ir_tail_s=ir_tail_s)
        return _seconds_to_samples(gap_s, PROGRAM_SAMPLE_RATE_HZ)

    bands: dict[str, tuple[float, float]] = {}
    gaps_n: dict[str, int] = {}
    for rb in roles:
        bands[rb.role] = band = _band(rb)
        gaps_n[rb.role] = _gap_n(_fitted_meta(rb, *band))

    schedule = _Schedule(PROGRAM_PHASE_MEASURE, channels, downstream_gain_db)
    if leading_pilot_gains_db is not None:
        pilot_role = roles[0].role if leading_pilot_role is None else leading_pilot_role
        pilot = next((rb for rb in roles if rb.role == pilot_role), None)
        if pilot is None:
            raise ValueError(f"leading_pilot_role {leading_pilot_role!r} is not a declared role")
        schedule.silence(AMBIENT_SEGMENT_ID, PILOT_AMBIENT_WINDOW_S)
        schedule.pilots(
            pilot.role, pilot.channel, bands[pilot.role], leading_pilot_gains_db,
            duration_s=pilot_duration_s, gap_s=pilot_gap_s,
        )
    schedule.guard(guard_s)
    arms = tuple(zip("wt", roles))
    sweeps = [(arm, rb, _occurrence_suffix(cycle)) for cycle in range(repeat_count) for arm, rb in arms]
    for index, (arm, rb, suffix) in enumerate(sweeps, start=1):
        schedule.stimulus(
            f"sweep_{arm}{suffix}", KIND_SWEEP, rb.role, rb.channel,
            bands[rb.role], durations[rb.role], gain_plan[rb.role],
        )
        if index < len(sweeps):
            schedule.gap(f"gap_{arm}_{sweeps[index][0]}{suffix}", gaps_n[rb.role])
    schedule.silence("tail", tail_s)
    return schedule.finish(courtesy_prelude=courtesy_prelude)


VERIFY_PILOT_ROLE = "summed"


def build_verify_program(
    fc_hz: float | None,
    *,
    measurement_band_hz: tuple[float, float] | None = None,
    sweep_band_hz: tuple[float, float] | None = None,
    gain_db: float = BASE_STIMULUS_PEAK_DBFS,
    guard_s: float = DEFAULT_VERIFY_GUARD_S,
    sweep_s: float = DEFAULT_VERIFY_SWEEP_S,
    tail_s: float = DEFAULT_VERIFY_TAIL_S,
    downstream_gain_db: float = 0.0,
    leading_pilot_gains_db: tuple[float, float] | None = None,
    pilot_duration_s: float = DEFAULT_PILOT_DURATION_S,
    pilot_gap_s: float = DEFAULT_PILOT_GAP_S,
    courtesy_prelude: bool = False,
    roles: Sequence[RoleBand] = (),
    sweep_duration_limits_s: Mapping[str, float] | None = None,
) -> ExcitationProgram:
    """Compose the VERIFY program: a mono summed sweep played through the
    applied production graph.

    ``fc_hz`` widens the low bound when the crossover is low:
    ``f1 = min(VERIFY_F_LO_HZ, fc/2)``. ``fc_hz=None`` is the NO-CROSSOVER mode,
    requiring ``measurement_band_hz``. ``sweep_band_hz`` overrides the sweep while
    retaining the crossover's pilot band.
    """
    if fc_hz is None:
        if measurement_band_hz is None:
            raise ValueError(
                "a no-crossover VERIFY requires the declared measurement_band_hz"
            )
        band_lo, band_hi = (float(measurement_band_hz[0]), float(measurement_band_hz[1]))
        if not (0 < band_lo < band_hi) or not math.isfinite(band_hi):
            raise ValueError("measurement_band_hz must be a positive ascending band")
        f1_hz = min(VERIFY_F_LO_HZ, band_lo)
    else:
        if not (fc_hz > 0) or not math.isfinite(fc_hz):
            raise SummedSweepUnavailable(
                SUMMED_REFUSE_FC_INVALID, "fc_hz must be finite and positive"
            )
        f1_hz = min(VERIFY_F_LO_HZ, fc_hz / 2.0)
    f2_hz = VERIFY_F_HI_HZ
    if sweep_band_hz is not None:
        f1_hz, f2_hz = map(float, sweep_band_hz)
        if not (0 < f1_hz < f2_hz < PROGRAM_SAMPLE_RATE_HZ / 2):
            raise ValueError("sweep_band_hz must lie between zero and Nyquist")
    if not f1_hz < f2_hz:
        raise ValueError("verify sweep band collapsed")
    if sweep_duration_limits_s:
        if not roles:
            raise ValueError("summed duration limits require the driven roles")
        sweep_s = summed_sweep_duration_s(
            f1_hz, f2_hz, roles, sweep_duration_limits_s, nominal_s=sweep_s,
        )

    schedule = _Schedule(PROGRAM_PHASE_VERIFY, 1, downstream_gain_db)
    if leading_pilot_gains_db is not None:
        if fc_hz is None:
            pilot_lo = max(VERIFY_PILOT_F_LO_HZ, band_lo)
            pilot_hi = min(VERIFY_PILOT_F_HI_HZ, band_hi)
            if not pilot_lo < pilot_hi:
                pilot_lo, pilot_hi = band_lo, band_hi
        else:
            pilot_lo = VERIFY_PILOT_F_LO_HZ
            pilot_hi = min(VERIFY_PILOT_F_HI_HZ, fc_hz / VERIFY_PILOT_FC_CLEARANCE_RATIO)
            if not pilot_lo < pilot_hi:
                pilot_lo, pilot_hi = fc_hz / 8.0, fc_hz / 4.0
        schedule.silence(AMBIENT_SEGMENT_ID, PILOT_AMBIENT_WINDOW_S)
        schedule.pilots(
            VERIFY_PILOT_ROLE, 0, (pilot_lo, pilot_hi), leading_pilot_gains_db,
            duration_s=pilot_duration_s, gap_s=pilot_gap_s,
        )
    schedule.guard(guard_s)
    schedule.stimulus("sweep_verify", KIND_SUMMED_SWEEP, None, 0, (f1_hz, f2_hz), sweep_s, gain_db)
    schedule.silence("tail", tail_s)
    program = schedule.finish(courtesy_prelude=courtesy_prelude)
    if sweep_band_hz is None:
        return program
    from jasper.audio_measurement.stimulus.harmonic_windows import required_pre_guard_s  # lazy: import cost

    sweep = program.segment("sweep_verify")
    required_n = math.ceil(required_pre_guard_s(segment_sweep_meta(sweep)) * PROGRAM_SAMPLE_RATE_HZ)
    quiet_n = round(preceding_silence_s(program, sweep) * PROGRAM_SAMPLE_RATE_HZ)
    extra_n = max(0, required_n - quiet_n)
    if not extra_n:
        return program
    segments = list(program.segments)
    sweep_index = segments.index(sweep)
    gap = segments[sweep_index - 1]
    segments[sweep_index - 1] = replace(gap, n_samples=gap.n_samples + extra_n)
    segments[sweep_index:] = [
        replace(segment, start_sample=segment.start_sample + extra_n)
        for segment in segments[sweep_index:]
    ]
    return _finalize(PROGRAM_PHASE_VERIFY, 1, segments, program.total_samples + extra_n)


SUMMED_REFUSE_FC_INVALID = "summed_sweep_fc_invalid"
SUMMED_REFUSE_DURATION_UNCLOSEABLE = "summed_sweep_duration_uncloseable"
SUMMED_REFUSE_LIMITS_INCOMPLETE = "summed_sweep_limits_incomplete"


def build_level_probe_program(
    role_band: RoleBand, gains_db: Sequence[float], *, sweep_band_hz: tuple[float, float],
    gap_s: float, downstream_gain_db: float, channels: int,
) -> ExcitationProgram:
    """The room, then one short sweep of the band per gain, quietest first (ADR-0365).

    Each burst is longer than the one before by whole cycles at the band's floor
    (at least :data:`LEVEL_PROBE_GROWTH_S`), so no two share a shape in any band.
    """
    return _level_probe(PROGRAM_PHASE_MEASURE, KIND_SWEEP, role_band.role, role_band.channel,
                        _intersect_band(role_band.band, *sweep_band_hz), gains_db, gap_s=gap_s,
                        downstream_gain_db=downstream_gain_db, channels=channels)


def build_summed_level_probe_program(
    gains_db: Sequence[float], *, sweep_band_hz: tuple[float, float], gap_s: float, downstream_gain_db: float,
) -> ExcitationProgram:
    """A driverless summed take's level probe: the same bursts, of its mono summed
    sweep's band, in the shape summed admission reads (ADR-0403)."""
    return _level_probe(PROGRAM_PHASE_VERIFY, KIND_SUMMED_SWEEP, None, 0, sweep_band_hz, gains_db, gap_s=gap_s,
                        downstream_gain_db=downstream_gain_db, channels=1)


def _level_probe(
    phase: str, kind: str, role: str | None, channel: int, band_hz: tuple[float, float],
    gains_db: Sequence[float], *, gap_s: float, downstream_gain_db: float, channels: int,
) -> ExcitationProgram:
    f1_hz, f2_hz = band_hz
    step_s = max(math.log(f2_hz / f1_hz) / f1_hz, LEVEL_PROBE_GROWTH_S)
    schedule = _Schedule(phase, channels, downstream_gain_db)
    schedule.silence(AMBIENT_SEGMENT_ID, PILOT_AMBIENT_WINDOW_S)
    for index, gain_db in enumerate(gains_db):
        schedule.stimulus(
            f"{LEVEL_PROBE_SEGMENT_PREFIX}{index}", kind, role, channel,
            band_hz, LEVEL_PROBE_BURST_S + index * step_s, gain_db,
        )
        schedule.silence(f"{LEVEL_PROBE_SEGMENT_PREFIX}gap_{index}", gap_s)
    return schedule.finish()


def is_level_probe(program: ExcitationProgram) -> bool:
    return any(segment.segment_id.startswith(LEVEL_PROBE_SEGMENT_PREFIX) for segment in program.segments)


class SummedSweepUnavailable(ValueError):
    def __init__(self, reason: str, message: str) -> None:
        super().__init__(message)
        self.reason = reason


def summed_sweep_duration_s(
    f1_hz: float,
    f2_hz: float,
    roles: Sequence[RoleBand],
    sweep_duration_limits_s: Mapping[str, float] | None,
    *,
    nominal_s: float = DEFAULT_VERIFY_SWEEP_S,
) -> float:
    """The longest phase-closing duration at or below the tightest role limit, or
    ``nominal_s`` when nothing binds (#2921)."""
    if not sweep_duration_limits_s:
        return nominal_s
    # A PARTIAL mapping is refused: an unlisted role would be fitted to no limit.
    missing = sorted(rb.role for rb in roles if rb.role not in sweep_duration_limits_s)
    if missing:
        raise SummedSweepUnavailable(
            SUMMED_REFUSE_LIMITS_INCOMPLETE,
            f"sweep duration limits cover only part of the summed sweep's roles; "
            f"{', '.join(missing)} would be fitted to no limit at all",
        )
    binding = min(float(sweep_duration_limits_s[rb.role]) for rb in roles)
    # Compare the REALIZED length — the kernel can round UP past the limit.
    realized = _sweep_meta(f1_hz, f2_hz, nominal_s, BASE_STIMULUS_PEAK_DBFS)
    if realized.duration_s <= binding:
        return realized.duration_s
    try:
        return phase_closing_duration_s(
            f1_hz, f2_hz, at_or_below_s=binding,
            sample_rate=PROGRAM_SAMPLE_RATE_HZ,
        )
    except ValueError as exc:
        raise SummedSweepUnavailable(
            SUMMED_REFUSE_DURATION_UNCLOSEABLE,
            f"a summed sweep over [{f1_hz:g},{f2_hz:g}] Hz cannot close its "
            f"phase within the {binding:g} s limit its drivers allow",
        ) from exc


def segment_stimulus(segment: ProgramSegment):
    """The exact float32 mono stimulus of one segment; a sample-count mismatch is
    a corrupt schedule."""
    import numpy as np

    if segment.kind not in STIMULUS_KINDS:
        raise ValueError("segment_stimulus is only defined for stimulus segments")
    assert segment.f1_hz is not None and segment.f2_hz is not None
    duration_approx = segment.n_samples / PROGRAM_SAMPLE_RATE_HZ
    sweep, meta = synchronized_swept_sine(
        f1=segment.f1_hz,
        f2=segment.f2_hz,
        duration_approx_s=duration_approx,
        sample_rate=PROGRAM_SAMPLE_RATE_HZ,
        amplitude_dbfs=segment.gain_db,
    )
    if meta.n_samples != segment.n_samples:
        raise ValueError(
            f"segment {segment.segment_id!r} stimulus reconstruction produced "
            f"{meta.n_samples} samples, schedule says {segment.n_samples}"
        )
    return np.asarray(sweep, dtype=np.float32)


def render_program_pcm(program: ExcitationProgram):
    import numpy as np

    pcm = np.zeros((program.total_samples, program.channels), dtype=np.float32)
    for seg in program.segments:
        if seg.kind == KIND_COURTESY_TONE:
            stim = courtesy_tone_stimulus(seg)
        elif seg.kind in STIMULUS_KINDS:
            stim = segment_stimulus(seg)
        else:
            continue
        assert seg.channel is not None
        pcm[seg.start_sample:seg.start_sample + seg.n_samples, seg.channel] = stim
    return pcm


def write_program_wav(path: str | Path, program: ExcitationProgram) -> None:
    import numpy as np
    from scipy.io import wavfile

    scaled = np.clip(render_program_pcm(program), -1.0, 1.0).astype(np.float64)
    scaled *= 32767.0
    # Truncation follows the signal, a third harmonic at -57 dB for a -46 dBFS sweep. Plain
    # rounding lifts a crest half a step over the declared peak, which admission refuses.
    crest = np.floor(np.abs(scaled).max(axis=0))
    np.clip(np.rint(scaled, out=scaled), -crest, crest, out=scaled)
    wavfile.write(str(path), program.sample_rate_hz, scaled.astype(np.int16))


def segment_sweep_meta(segment: ProgramSegment) -> SweepMeta:
    """Reconstructed from the schedule the way :func:`segment_stimulus`
    reconstructs the PCM, so ``L`` here is the ``L`` that was played."""
    if segment.f1_hz is None or segment.f2_hz is None:
        raise ValueError(
            f"segment {segment.segment_id!r} declares no sweep band"
        )
    meta = synchronized_sweep_metadata(
        f1=float(segment.f1_hz),
        f2=float(segment.f2_hz),
        duration_approx_s=segment.n_samples / float(PROGRAM_SAMPLE_RATE_HZ),
        sample_rate=PROGRAM_SAMPLE_RATE_HZ,
        amplitude_dbfs=float(segment.gain_db),
    )
    if meta.n_samples != segment.n_samples:
        raise ValueError(
            f"segment {segment.segment_id!r} sweep reconstruction produced "
            f"{meta.n_samples} samples, schedule says {segment.n_samples}"
        )
    return meta


def preceding_silence_s(program: ExcitationProgram, segment: ProgramSegment) -> float:
    """Seconds of scheduled silence immediately before ``segment`` starts.

    The MESM gaps are sized by the PRECEDING sweep's ``L`` while the FOLLOWING
    sweep's harmonic windows are sized by its own, and on the shipped MEASURE
    program that difference decides whether a woofer repeat's H3 window is clean.
    """
    start = int(segment.start_sample)
    ends = [
        other.start_sample + other.n_samples
        for other in program.known_audible_segments()
        if other.segment_id != segment.segment_id
        and other.start_sample + other.n_samples <= start
    ]
    last_end = max(ends) if ends else 0
    return (start - last_end) / float(program.sample_rate_hz)
