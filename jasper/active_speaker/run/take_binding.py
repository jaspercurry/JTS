# SPDX-FileCopyrightText: 2026 Jasper Curry
# SPDX-License-Identifier: Apache-2.0

"""Bind each captured take to its analysis, its banked record and its verdict."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import TYPE_CHECKING, Any, Mapping

from jasper.active_speaker.crossover.summed_alignment import timing_prior
from jasper.active_speaker.plan.phases import PHASE_CHECK, PHASE_MEASURE, PHASE_TIMING
from jasper.active_speaker.plan.programs import gate_exemption
from jasper.active_speaker.refusals import REASON_INTERNAL_ERROR, TakeVerdict
from jasper.active_speaker.run.analysis_provenance import (
    analysis_blocks, enrich_capture_record, take_distance_m, take_trusted_bands,
)
from jasper.active_speaker.run.take_verdict import assess
from jasper.active_speaker.takes.impulses import IMPULSES_KEY, write_take_impulses
from jasper.audio_measurement.bundles import BundleError
from jasper.audio_measurement.geometry.rig import load_declared_geometry
from jasper.audio_measurement.stimulus.program import PROGRAM_PHASE_MEASURE, ExcitationProgram
from jasper.platform.log_event import log_event

if TYPE_CHECKING:
    from jasper.active_speaker.capture.play_context import CaptureProvenanceRecorder
    from jasper.active_speaker.capture.wired_stimulus import CapturedRecordStore
    from jasper.active_speaker.plan.programs import PoseLevel
    from jasper.active_speaker.run.analysis_session import CrossoverV2Session
    from jasper.active_speaker.takes.manifest import RunManifest
    from jasper.audio_measurement.program_analysis.model import ProgramAnalysis

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class _Take:
    """One analysed take. ``phase`` is the one its plan gives it, never ``program.phase``: a timing
    take plays VERIFY's sweep, and a lateral take of one driver plays MEASURE's."""

    index: int
    phase: str
    program: ExcitationProgram
    analysis: ProgramAnalysis


@dataclass
class TakeBinding:
    """The two hooks of a run's record store, and the executor's ``grade``.

    ``evidence`` is the ``meta`` that ``capture_analysis.bind_production_analyze`` fills.
    """

    conductor: CrossoverV2Session
    records: CapturedRecordStore
    manifest: RunManifest
    evidence: Mapping[str, Any]
    provenance: CaptureProvenanceRecorder | None = None
    check_target_capture_dbfs: float | None = None
    diameters_mm_by_target: Mapping[str, float] = field(default_factory=dict)
    #: Each take from its analysis to its bank, by take id, or what its analysis raised.
    _takes: dict[str, _Take | Exception] = field(init=False, default_factory=dict)

    def __post_init__(self) -> None:
        self.records.enrich, self.records.after_bank = self.enrich, self.after_bank

    def enrich(self, capture: Any, record: Mapping[str, Any]) -> dict[str, Any]:
        captured = self.provenance.take() if self.provenance is not None else None
        record = self.manifest.capture_record(record)
        first_bounce_s, bands = self._declared_room(record)
        fields: dict[str, Any]
        try:
            take = self._analysed(capture, record, first_bounce_s)
            fields = {**self.evidence.get("capture_provenance", {}).get(take.phase, {}),
                      **analysis_blocks(take.analysis, take.program, bands)}
        except Exception as exc:  # noqa: BLE001 - bank raw evidence before the executor propagates failure
            self._takes[record["take_id"]] = exc
            fields = {"analysis_error": {"code": REASON_INTERNAL_ERROR, "error_type": type(exc).__name__}}
        else:
            self._takes[record["take_id"]] = take
            fields[IMPULSES_KEY] = self._kept_impulses(record["take_id"], take.analysis, capture)
        return enrich_capture_record({
            **record, **fields, "mark_distance_m": record.get("mark_distance_m"),
            **({"provenance": captured.to_dict()} if captured is not None else {}),
        }, layout=self.conductor.source_preset.channel_map.layout)

    def after_bank(self, record: Mapping[str, Any], _record_id: str) -> None:
        take = self._takes.pop(record["take_id"])
        if isinstance(take, _Take) and take.phase == PHASE_TIMING and self.conductor.timing_prior is None:
            self.conductor.set_timing_prior(timing_prior(record, take.analysis))

    def grade(self, record: Mapping[str, Any], *, level_verdict: TakeVerdict | None = None,
              level_asked_dbfs: float | None = None, pose_level: PoseLevel | None = None) -> TakeVerdict:
        """The verdict of a take :meth:`enrich` read, before it banks. It runs in the executor's worker."""
        take = self._takes[record["take_id"]]
        if isinstance(take, Exception):
            raise take
        conductor, prior = self.conductor, None
        if level_verdict is not None and not level_verdict.ok:
            prior = level_verdict
        elif take.phase == PHASE_CHECK:
            prior = conductor.check_verdict(take.analysis, take.program)
        measured: dict[str, Any] = {}
        if take.program.phase == PROGRAM_PHASE_MEASURE:
            measured = dict(caps_dbfs=conductor.caps_dbfs, session_volume_db=conductor.excitation.session_volume_db,
                            spl_stop_db_spl=conductor.spl_stop_db_spl,
                            raise_rides_next=conductor.raise_rides_next(take.index),
                            reads_timing=conductor.reads_timing(take.index))
        assessed = assess(take.analysis, phase=take.program.phase, program=take.program,
                          spl=(record.get("capture_integrity") or {}).get("spl"),
                          gain_ceiling_db=conductor.measure_gain_ceiling_db, level_verdict=level_verdict,
                          prior_verdict=prior, pose_level=pose_level, level_asked_dbfs=level_asked_dbfs, **measured)
        if (prior is None and take.phase == PHASE_MEASURE
                and any(key.startswith("next_gain_db.") for key in assessed.evidence)):
            conductor.rearm_measure_after_transient(assessed)
        return assessed

    def _analysed(self, capture: Any, record: Mapping[str, Any], first_bounce_s: float | None) -> _Take:
        played = getattr(capture, "program", None) or record.get("program")
        if played is None:
            raise KeyError("program")
        conductor = self.conductor
        index = record.get("capture_index", record["index"])
        phase, program = conductor.phase_of_index(index), ExcitationProgram.from_dict(played)
        priors = (conductor.check_priors() if phase == PHASE_CHECK else
                  conductor.measure_priors() if phase == PHASE_MEASURE else
                  conductor.lateral_priors())
        if phase == PHASE_CHECK and self.check_target_capture_dbfs is not None:
            priors = replace(priors, target_capture_dbfs=self.check_target_capture_dbfs)
        # See ADR-0400.
        kind = record.get("pose_kind")
        exemption = gate_exemption(kind, driver=record.get("pose_driver") or "",
                                   distance_m=take_distance_m(kind, record.get("mark_distance_m")))
        analysis = conductor.analyze(
            program, capture, priors,
            replace(conductor.capture_geometry(index), declared_first_bounce_s=first_bounce_s,
                    gate_exempt_reason=exemption), phase=phase,
        )
        calibration = self.evidence.get("calibration", {}).get(phase, {})
        self.manifest.calibration = {"id": calibration.get("calibration_id"),
                                     "curve_fingerprint": calibration.get("curve_fingerprint")}
        return _Take(index, phase, program, analysis)

    def _declared_room(self, record: Mapping[str, Any]) -> tuple[float | None, dict[str, dict[str, Any]] | None]:
        """The take's first bounce in the declared room, which bounds its gate
        (#3665 item 10), and the band each window banks (ADR-0366 §3), from one read."""
        kind, distance_m = record.get("pose_kind"), record.get("mark_distance_m")
        try:
            room = load_declared_geometry()
            bands = take_trusted_bands(kind=kind, distance_m=distance_m, driver=record.get("pose_driver") or "",
                                       roles=tuple(band.role for band in self.conductor.roles_bands),
                                       diameters_mm_by_target=self.diameters_mm_by_target, room=room)
            return None if room is None else room.first_bounce_s(take_distance_m(kind, distance_m)), bands
        except (OSError, ValueError) as exc:
            # The take gates to the default bound and its curves bank no band; their readers refuse by name.
            log_event(logger, "correction.take_band_not_banked", level=logging.WARNING,
                      take_id=record["take_id"], error_type=type(exc).__name__)
            return None, None

    def _kept_impulses(self, take_id: str, analysis: ProgramAnalysis, capture: Any) -> dict[str, Any] | None:
        """The take record's impulses block once they are written beside its
        recording, or ``None`` when none were kept (a CHECK take).

        A failed write costs only the saved copy: the raw recording stays, so the
        impulses remain recomputable.
        """
        bundle_dir = getattr(getattr(self.records, "capture", None), "bundle_dir", None)
        if bundle_dir is None:
            return None
        try:
            return write_take_impulses(Path(bundle_dir), take_id, analysis,
                                       recording=getattr(capture, "wav_path", None) or None)
        except (OSError, BundleError) as exc:
            log_event(logger, "correction.take_impulses_not_saved", level=logging.WARNING,
                      take_id=take_id, error_type=type(exc).__name__)
            return None
