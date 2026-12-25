# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""One banked round, as the FLOW banks it — the shared real-shape fixture.
See ADR-0260.
"""

from __future__ import annotations

from tests.run_manifest_fixture import write_manifest

import asyncio
import json
import math
from dataclasses import dataclass, replace
from types import SimpleNamespace
from unittest import mock
from pathlib import Path
from typing import Any, Mapping, Sequence

import numpy as np

from jasper.audio_measurement.bundles import record_artifact
from jasper.platform.atomic_io import atomic_write_json
from jasper.audio_measurement.calibration import store_calibration
from jasper.audio_measurement.wired_capture import WiredMicDevice, WiredRecording, mint_wired_answer
from jasper.active_speaker.capture_provenance import CaptureProvenance, CaptureProvenanceRecorder
from jasper.active_speaker.crossover_v2.wired_stimulus import CapturedRecordStore, place_wired_answer
from jasper.active_speaker.run_manifest import RunManifest
from jasper.active_speaker.plan_run import PlanCapture, run_plan
from jasper.active_speaker.crossover_v2.measure_spec import MeasureSpec
from jasper.active_speaker.crossover_v2.refusal_copy import TakeVerdict
from jasper.web.correction_crossover_v2_evidence import bind_production_analyze
from jasper.web.correction_run_host import bind_plan_analysis
from tests.crossover_v2_fixtures import (
    FakeSeams, _check_analysis, _conductor, _measure_analysis, _verify_analysis, smooth_pose_curve,
)
from tests.engine_twin import FakePlay, FakeSeams as TwinSeams, twin_door
from jasper.audio_measurement.program import ExcitationProgram, build_verify_program, render_program_pcm
from jasper.audio_measurement.wired_capture import encode_wav_s32
from jasper.active_speaker.bundles import open_bundle
from jasper.active_speaker.commissioning_evidence_store import (
    EVIDENCE_ROOT,
    CommissioningEvidenceStore,
)
from jasper.active_speaker import angle_capture, bundles, measurement_programs
from jasper.active_speaker.measurement_programs import Pose
from jasper.active_speaker.crossover_v2 import spatial
from jasper.active_speaker.crossover_v2.capture_plan import position_geometry
from jasper.active_speaker.crossover_v2.contracts import (
    DESIGN_AXIS_DEG,
    DRIVER_ROLE_TWEETER,
    DRIVER_ROLE_WOOFER,
)
from jasper.active_speaker.crossover_v2.journey import (
    PHASE_CHECK,
    PHASE_LATERAL,
    PHASE_MEASURE,
    PHASE_TIMING,
    PHASE_VERIFY,
)
from jasper.active_speaker.crossover_v2.record_store import (
    BankedRecordStore,
)
from jasper.active_speaker.crossover_v2 import round_inputs as round_paths
from jasper.active_speaker.crossover_v2.round_inputs import (
    PACKET_FILENAME, ROUND_PACKET_SCHEMA, default_out, read_run_manifest, round_inputs, with_records,
)
from jasper.active_speaker.round_bank import BankedRound, bank_round
from jasper.active_speaker.round_catalog import round_calls
from jasper.active_speaker.round_packet import banked_evidence

from tests.active_speaker_fixtures import mono_output_topology


#: The two SHAPES ``bank_measure_round`` can bank, spelled as the topology
#: fixture's own group modes so a round's bundle and its solos cannot disagree
#: about how many branches the speaker has.
__all__ = [
    "MODE_TWO_WAY",
    "MODE_WAY1",
    "SEAT_BAND_HZ",
    "SEAT_GRID_HZ",
    "SOLO_BAND_HZ",
    "SOLO_GRID_HZ",
    "VERIFY_GRID_HZ",
    "bank_round_beside",
    "bank_measure_round",
    "bank_seat_round",
    "bank_verify_round",
    "store_banked_evidence",
]


MODE_TWO_WAY = "active_2_way"
MODE_WAY1 = "full_range_passive"

#: The per-driver solos' grid and each driver's own swept band. One band for
#: both roles keeps ``BranchPair.sum_band_hz`` equal to it, so a pin can state
#: the compared span without re-deriving a union.
SOLO_BAND_HZ = (200.0, 12000.0)
SOLO_GRID_HZ = np.linspace(SOLO_BAND_HZ[0], SOLO_BAND_HZ[1], 256)
#: The solos' gate, ms: a speaker reader reads the gated window, and its
#: trusted floor (2.5 / T) sits under the solos' band.
_SOLO_GATE_MS = 15.0

#: The grid the VERIFY capture's own banked curve sits on. Deliberately NOT
#: the solos' grid: the persisted VERIFY pair is on the capture's own
#: frequencies, and a reader that handed one back for the other would pass a
#: same-grid fixture.
VERIFY_GRID_HZ = np.geomspace(SOLO_BAND_HZ[0], SOLO_BAND_HZ[1], 301)

#: A seat take is the room's own measurement, full-band on the shared basis
#: every retained pose curve is sampled onto.
SEAT_BAND_HZ = spatial.LATERAL_EVIDENCE_BAND_HZ
SEAT_GRID_HZ = spatial.lateral_evidence_grid_hz()

#: Where the fixture's two synthetic branches cross. A SHAPE knob, not a
#: measured corner: it only has to sit inside :data:`SOLO_BAND_HZ` so the
#: summed prediction has a crossover region inside the compared span.
_CROSSOVER_HZ = 1800.0
_CAPTURE_SESSION_ID = "capture-1"
_NO_DOCUMENT = Path("/nonexistent")


def _lr4(freqs_hz: np.ndarray, *, highpass: bool) -> np.ndarray:
    """One LR4 branch: an in-phase aligned pair sums flat through Fc."""
    s = 1j * (np.asarray(freqs_hz, dtype=float) / _CROSSOVER_HZ)
    butter2 = (s**2 if highpass else 1.0) / (s**2 + math.sqrt(2.0) * s + 1.0)
    return butter2**2


def _pose_curves(mode: str) -> tuple[spatial.LateralPoseCurve, ...]:
    """This shape's solos as the curve value both banked shapes carry."""
    branches = (
        (("full_range", np.ones_like(SOLO_GRID_HZ, dtype=complex)),)
        if mode == MODE_WAY1 else (
            (DRIVER_ROLE_WOOFER, _lr4(SOLO_GRID_HZ, highpass=False)),
            (DRIVER_ROLE_TWEETER, _lr4(SOLO_GRID_HZ, highpass=True)),
        )
    )
    return tuple(
        smooth_pose_curve(
            role=role, freqs_hz=SOLO_GRID_HZ, complex_tf=tf, band_hz=SOLO_BAND_HZ, gate_window_ms=_SOLO_GATE_MS,
        )
        for role, tf in branches
    )


def _solo_curves(mode: str) -> list[dict[str, Any]]:
    """This shape's per-driver solos, through the ONE banked-curve serializer."""
    return [spatial.pose_curve_record(curve) for curve in _pose_curves(mode)]


def _tilted(
    curves: tuple[spatial.LateralPoseCurve, ...], db_per_octave: float,
) -> tuple[spatial.LateralPoseCurve, ...]:
    """The same solos through a per-octave tilt — one LADDER rung's shape."""
    if not db_per_octave:
        return curves
    return tuple(
        smooth_pose_curve(
            role=curve.role, freqs_hz=curve.freqs_hz,
            complex_tf=curve.complex_tf * 10.0 ** (
                db_per_octave
                * np.log2(curve.freqs_hz / curve.band_hz[0]) / 20.0
            ),
            band_hz=curve.band_hz, gate_window_ms=curve.gate_window_ms,
        )
        for curve in curves
    )


def _open_round(
    root: Path, name: str, mode: str, round_id: str,
) -> tuple[Path, BankedRecordStore, str]:
    """``<round-dir>/bundle/<round_id>/`` with a real evidence store on it."""
    round_dir = Path(root) / name
    with mock.patch.object(bundles, "uuid", SimpleNamespace(uuid4=lambda: SimpleNamespace(hex=round_id))):
        info = open_bundle(
            mono_output_topology(mode=mode),
            calibration_id="calibration-test",
            sessions_dir=round_dir / "bundle",
        )
    assert info is not None, "open_bundle refused to open a fixture bundle"
    store = CommissioningEvidenceStore.open(
        Path(str(info["bundle_dir"])), expected_session_id=str(info["session_id"]),
    )
    return round_dir, BankedRecordStore(
        evidence=store, capture_session_id=_CAPTURE_SESSION_ID,
    ), str(info["session_id"])


def _bank(store: BankedRecordStore, *records: Mapping[str, Any]) -> None:
    """Every record through the store that writes it, in bank order."""

    async def _run() -> None:
        for record in records:
            await store.bank(record)

    asyncio.run(_run())


def store_banked_evidence(round_dir: Path) -> None:
    """Store a fixture round's evidence in its ``packet.json``, keeping what the
    file already holds, as ``round_packet.write_round_packet`` names it."""
    stored = banked_evidence(round_inputs(round_dir))
    path = round_dir / PACKET_FILENAME
    packet = json.loads(path.read_text()) if path.is_file() else {}
    atomic_write_json(path, {"schema": ROUND_PACKET_SCHEMA, "round_id": round_dir.name, **packet, **stored})


# --------------------------------------------------------------------------- #
# the flow-banked take shape (moved from spatial/records.py: no product path
# calls these any more — session.TuningSession._bank and
# run_manifest.RunManifest.allocate_take_id are the engine's own producers)
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class LateralPose:
    """One accepted pose in the lateral walk."""

    pose_id: str
    index: int
    attempt: int
    prompt: str
    role: str
    offset_cm: float
    at_mark: bool
    curves: tuple[spatial.LateralPoseCurve, ...]

    def curve(self, role: str) -> spatial.LateralPoseCurve | None:
        for curve in self.curves:
            if curve.role == role:
                return curve
        return None


def pose_kind_fields(
    geometry: spatial.PositionGeometry, *, gating_applied: bool | None = None,
) -> dict[str, Any]:
    """Measured geometry and analysis facts shared by retained takes."""
    return {
        "mark_distance_m": geometry.mark_distance_m,
        "pose_kind": geometry.kind,
        **({"gating_applied": gating_applied} if gating_applied is not None else {}),
        **({
            "seat_offset_m": list(geometry.seat_offset_m) if geometry.seat_offset_m is not None else None,
        } if geometry.kind != measurement_programs.POSE_KIND_BEARING else {}),
    }


def take_id_for(position_id: str, attempt: int) -> str:
    """One take's id, as every builder that mints one spells it."""
    return f"{position_id}_a{int(attempt):02d}"


@dataclass(frozen=True)
class TakeClaim:
    """What the SESSION claimed around one take, on every record it banks."""

    measure_kind: str = ""
    baseline_record_id: str = ""
    candidate_id: str = ""
    level_db: float | None = None
    stimulus_dbfs: float | None = None
    incident: str = ""
    wav_path: str = ""
    #: Which of :func:`~jasper.active_speaker.crossover_v2.spatial.phase_composition`'s
    #: two words the banked curves carry. ``""`` where it says neither, and
    #: ABSENT from the record there: an unstated composition must not read as
    #: either one.
    phase_composition: str = ""


def _take_identity(
    *,
    position_id: str,
    phase: str,
    index: int,
    attempt: int,
    run_id: str,
    wav_sha256: str | None,
    graph_fingerprint: str = "",
    claim: TakeClaim = TakeClaim(),
) -> dict[str, Any]:
    """The identity block every retained take carries, whatever kind it is."""
    return {
        "phase": phase,
        "index": index,
        "attempt": attempt,
        "take_id": take_id_for(position_id, attempt),
        "run_id": run_id,
        "wav_sha256": wav_sha256,
        "measure_kind": claim.measure_kind,
        "graph_fingerprint": graph_fingerprint,
        "baseline_record_id": claim.baseline_record_id,
        "candidate_id": claim.candidate_id,
        # Stated or absent, never a guessed default: see TakeClaim.
        **(
            {"phase_composition": claim.phase_composition}
            if claim.phase_composition
            else {}
        ),
        "level_db": claim.level_db,
        "stimulus_dbfs": claim.stimulus_dbfs,
        "incident": claim.incident,
        "wav_path": claim.wav_path,
    }


def cloud_position_record(
    *,
    position_id: str,
    phase: str,
    index: int,
    attempt: int,
    prompt: str,
    wide: bool,
    role: str,
    geometry: spatial.PositionGeometry,
    captured_at: float,
    session_id: str,
    gate_window_ms: float | None,
    gate_floor_source: str | None,
    validity_floor_hz: float | None,
    gating_applied: bool,
    summed_ripple_db: float | None,
    glitch_detected: bool,
    wav_sha256: str | None,
    graph_fingerprint: str = "",
    curves: Sequence[Mapping[str, Any]] = (),
    claim: TakeClaim = TakeClaim(),
) -> dict[str, Any]:
    """One retained cloud position, as a banked record."""
    return {
        "position_id": position_id,
        **_take_identity(
            position_id=position_id, phase=phase, index=index, attempt=attempt,
            run_id=session_id, wav_sha256=wav_sha256,
            graph_fingerprint=graph_fingerprint, claim=claim,
        ),
        "prompt": prompt,
        "wide": wide,
        # The position's named question: the prompt string alone cannot be
        # parsed back into a role, so the label rides the record explicitly.
        "role": role,
        "position_deg": geometry.degrees,
        "position_axis": geometry.axis,
        "vertical_deg": geometry.vertical_deg,
        "captured_at": captured_at,
        "gate_window_ms": gate_window_ms,
        "gate_floor_source": gate_floor_source,
        "validity_floor_hz": validity_floor_hz,
        "summed_ripple_db": summed_ripple_db,
        "glitch_detected": glitch_detected,
        "curves": [dict(curve) for curve in curves],
        **pose_kind_fields(geometry, gating_applied=gating_applied),
    }


def lateral_pose_record(
    pose: LateralPose,
    *,
    geometry: spatial.PositionGeometry,
    lateral_consumer: str,
    run_id: str,
    graph_fingerprint: str,
    captured_at: str,
    wav_sha256: str | None,
    claim: TakeClaim = TakeClaim(),
    gating_applied: bool | None = None,
) -> dict[str, Any]:
    """One lateral capture with its actual pose, purpose and analyzed curves."""
    if geometry.degrees is None:
        raise ValueError("a lateral pose commands a horizontal bearing; this geometry declares none")
    return {
        "pose_id": pose.pose_id,
        **_take_identity(
            position_id=pose.pose_id, phase=PHASE_LATERAL, index=pose.index,
            attempt=pose.attempt, run_id=run_id, wav_sha256=wav_sha256,
            graph_fingerprint=graph_fingerprint, claim=claim,
        ),
        "prompt": pose.prompt,
        "role": pose.role,
        "position_deg": int(geometry.degrees),
        "position_axis": spatial.POSITION_AXIS_HORIZONTAL,
        "vertical_deg": int(geometry.vertical_deg),
        "offset_cm": float(pose.offset_cm),
        "at_mark": bool(pose.at_mark),
        "lateral_consumer": lateral_consumer,
        "captured_at": captured_at,
        "curves": [spatial.pose_curve_record(curve) for curve in pose.curves],
        **pose_kind_fields(geometry, gating_applied=gating_applied),
    }


def phase_capture_record(
    *,
    phase: str,
    index: int,
    attempt: int,
    run_id: str,
    graph_fingerprint: str,
    captured_at: str,
    wav_sha256: str | None,
    prompt: str = "",
    curves: Sequence[Mapping[str, Any]] = (),
    claim: TakeClaim = TakeClaim(),
) -> dict[str, Any]:
    """One banked take for a phase that prompts no spot: CHECK, MEASURE, VERIFY."""
    identity = _take_identity(
        position_id=f"{phase}_{index:02d}",
        phase=phase, index=index, attempt=attempt,
        run_id=run_id, wav_sha256=wav_sha256,
        graph_fingerprint=graph_fingerprint, claim=claim,
    )
    return {
        # No prompted spot of its own, so the position id IS the take id.
        "position_id": identity["take_id"],
        **identity,
        "captured_at": captured_at,
        "prompt": prompt,
        "position_deg": DESIGN_AXIS_DEG,
        "position_axis": spatial.POSITION_AXIS_HORIZONTAL,
        "vertical_deg": 0,
        "pose_kind": measurement_programs.POSE_KIND_BEARING,
        "curves": [dict(curve) for curve in curves],
    }


def timing_take_record(
    *,
    index: int,
    attempt: int,
    run_id: str,
    stimulus_id: str,
    graph_fingerprint: str,
    captured_at: str,
    validity_floor_hz: float | None,
    gate_window_ms: float | None,
    summed_ripple_db: float | None,
    glitch_detected: bool,
    wav_sha256: str | None,
    prompt: str = "",
    curves: Sequence[Mapping[str, Any]] = (),
    claim: TakeClaim = TakeClaim(),
) -> dict[str, Any]:
    """The timing take's retained record (ADR-0319): a cloud position's shape,
    minus the group, plus WHAT was played (``stimulus_id``) and WHICH graph it
    went through (``graph_fingerprint``).
    """
    identity = _take_identity(
        position_id=f"{PHASE_TIMING}_{index:02d}",
        phase=PHASE_TIMING, index=index, attempt=attempt,
        run_id=run_id, wav_sha256=wav_sha256,
        graph_fingerprint=graph_fingerprint, claim=claim,
    )
    return {
        # No prompted spot of its own, so the position id IS the take id.
        "position_id": identity["take_id"],
        **identity,
        "stimulus_id": stimulus_id,
        "prompt": prompt,
        "position_deg": DESIGN_AXIS_DEG,
        "position_axis": spatial.POSITION_AXIS_HORIZONTAL,
        "vertical_deg": 0,
        "pose_kind": measurement_programs.POSE_KIND_BEARING,
        "captured_at": captured_at,
        "validity_floor_hz": validity_floor_hz,
        "gate_window_ms": gate_window_ms,
        "summed_ripple_db": summed_ripple_db,
        "glitch_detected": glitch_detected,
        "curves": [dict(curve) for curve in curves],
    }


#: The pose a capture with no prompted move of its own was taken at.
_DESIGN_AXIS_GEOMETRY = spatial.PositionGeometry(
    axis=spatial.POSITION_AXIS_HORIZONTAL,
    degrees=0,
    mark_distance_m=spatial.MARK_DISTANCE_M,
)


def bank_measure_round(
    root: Path,
    *,
    name: str = "r1-measure",
    mode: str = MODE_TWO_WAY,
    candidates: Sequence[str] = (),
) -> Path:
    """One STAGE-1 round directory, as the flow banks it."""
    round_dir, store, session_id = _open_round(root, name, mode, "r1")
    stamp = {
        "run_id": session_id,
        "graph_fingerprint": "fp-entry-graph",
        "captured_at": "2026-08-31T22:00:00Z",
        "wav_sha256": "a" * 64,
    }
    poses = [
        lateral_pose_record(
            LateralPose(
                pose_id=f"lateral_{3 + rung:02d}", index=3 + rung, attempt=1,
                prompt="", role="", offset_cm=0.0, at_mark=True,
                curves=_tilted(_pose_curves(mode), float(rung)),
            ),
            geometry=spatial.PositionGeometry(
                spatial.POSITION_AXIS_HORIZONTAL, 7, spatial.MARK_DISTANCE_M,
            ),
            lateral_consumer="fc_selector",
            claim=TakeClaim(candidate_id=candidate_id), **stamp,
        )
        for rung, candidate_id in enumerate(candidates or ("",))
    ]
    takes = (
        # CHECK computes no transfer function, so it banks an empty curve list
        # — the writer's own shape, not an omission here.
        phase_capture_record(
            phase=PHASE_CHECK, index=1, attempt=1, curves=(), **stamp,
        ),
        phase_capture_record(
            phase=PHASE_MEASURE, index=2, attempt=1, curves=_solo_curves(mode),
            **stamp,
        ),
        # At least one lateral pose, so a reader selecting the MEASURE take
        # has a sibling take of another phase to pass over rather than a clear
        # field.
        *poses,
        timing_take_record(
            index=3 + len(poses), attempt=1,
            stimulus_id="prog-entry",
            # Plausible values so the record is whole, never a number any pin reads.
            validity_floor_hz=200.0, gate_window_ms=7.0, summed_ripple_db=1.0,
            glitch_detected=False, **stamp,
        ),
    )
    # Every take of a speaker round states its purpose, as the executor stamps it.
    _bank(store, *({**take, "measurement_purpose": measurement_programs.PURPOSE_SPEAKER} for take in takes))
    write_manifest(round_dir, program="room" if name == "r3-seat" else "speaker")
    return round_dir


def bank_verify_round(
    root: Path,
    *,
    name: str = "r2-verify",
    measured_db: np.ndarray | None = None,
) -> Path:
    """One STAGE-2 round directory, as the flow banks it."""
    round_dir, store, session_id = _open_round(root, name, MODE_TWO_WAY, "r2")
    measured = (
        np.full(VERIFY_GRID_HZ.shape, -30.0)
        if measured_db is None else np.asarray(measured_db, dtype=float)
    )
    stamp = {
        "run_id": session_id,
        "graph_fingerprint": "fp-applied-graph",
        "captured_at": "2026-08-31T23:00:00Z",
        "wav_sha256": "c" * 64,
    }
    _bank(
        store,
        phase_capture_record(
            phase=PHASE_VERIFY, index=1, attempt=1,
            curves=[
                spatial.pose_curve_record(
                    smooth_pose_curve(
                        role="summed", freqs_hz=VERIFY_GRID_HZ,
                        complex_tf=10.0 ** (measured / 20.0),
                        band_hz=SOLO_BAND_HZ,
                    )
                )
            ],
            **stamp,
        ),
    )
    write_manifest(round_dir, program="room" if name == "r3-seat" else "speaker")
    return round_dir


def _seat_capture(
    store: BankedRecordStore, program: ExcitationProgram, index: int, magnitude: np.ndarray,
) -> dict[str, Any]:
    stimulus = render_program_pcm(program)[:, 0]
    spectrum = np.fft.rfft(stimulus)
    freqs = np.fft.rfftfreq(len(stimulus), 1 / program.sample_rate_hz)
    signal = np.fft.irfft(spectrum * 10 ** (np.interp(freqs, SEAT_GRID_HZ, magnitude) / 20), n=len(stimulus))
    signal = np.concatenate((np.zeros(800), signal, np.zeros(5000)))
    wav = encode_wav_s32((signal * (2**31 - 1)).astype(np.int32), sample_rate_hz=program.sample_rate_hz)
    path = store.evidence.bundle_dir / "summed" / f"seat-{index}.wav"
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(wav)
    artifact = store.evidence.identify_artifact(f"summed/{path.name}")
    record_artifact(store.evidence.bundle_dir, artifact.relative_path, kind="jts_measurement_capture")
    return {"wav_path": artifact.relative_path, "wav_sha256": artifact.sha256,
            "program": program.to_dict(), "measurement_status": "captured",
            "graph_scope": "candidate", "candidate_id": "fixture-speaker"}


def bank_seat_round(
    root: Path,
    *,
    name: str = "r3-seat",
    magnitudes_db: Sequence[np.ndarray] | None = None,
) -> Path:
    """One SEAT round directory: the ``seat/cube`` walk, as the flow banks it."""
    round_dir, store, session_id = _open_round(root, name, MODE_TWO_WAY, "r3")
    stops = angle_capture.resolve_request(
        angle_capture.request_for_preset(measurement_programs.run_preset("room", "seat_cube"))
    )
    magnitudes = (
        [np.full(SEAT_GRID_HZ.shape, -30.0)] * len(stops)
        if magnitudes_db is None
        else [np.asarray(magnitude, dtype=float) for magnitude in magnitudes_db]
    )
    stamp = {
        "run_id": session_id,
        "graph_fingerprint": "fp-applied-graph",
        "captured_at": "2026-09-01T00:00:00Z",
        "wav_sha256": "d" * 64,
    }
    program = build_verify_program(2500, sweep_band_hz=SEAT_BAND_HZ, sweep_s=0.5)
    _bank(
        store,
        *(
            {**lateral_pose_record(
                LateralPose(
                    pose_id=f"lateral_{stop.index:02d}", index=stop.index, attempt=1,
                    prompt=stop.prompt.text, role=stop.prompt.role,
                    offset_cm=0.0, at_mark=False,
                    curves=(
                        smooth_pose_curve(
                            role="summed", freqs_hz=SEAT_GRID_HZ,
                            complex_tf=10.0 ** (magnitude / 20.0),
                            band_hz=SEAT_BAND_HZ,
                        ),
                    ),
                ),
                geometry=position_geometry(stop.prompt),
                lateral_consumer="forward_model_evidence",
                gating_applied=False,
                **stamp,
            ), **_seat_capture(store, program, stop.index, magnitude), "measurement_purpose": measurement_programs.PURPOSE_ROOM}
            for stop, magnitude in zip(stops, magnitudes)
        ),
    )
    write_manifest(round_dir, program="room" if name == "r3-seat" else "speaker")
    return round_dir


def bank_round_beside(
    session_dir: Path, *, design_draft_path: Path | None = None, applied_profile_path: Path | None = None,
    repeat_floor_path: Path | None = None, declared_geometry_path: Path | None = None, **kwargs: Any,
) -> BankedRound:
    """``bank_round`` on a box that holds the documents named here, and none of the others."""
    with mock.patch.multiple(
        round_paths,
        DRIVERS_DEFAULT_PATH=design_draft_path or _NO_DOCUMENT,
        APPLIED_PROFILE_DEFAULT_PATH=applied_profile_path or _NO_DOCUMENT,
        REPEAT_FLOOR_DEFAULT_PATH=repeat_floor_path or _NO_DOCUMENT,
        DECLARED_GEOMETRY_DEFAULT_PATH=declared_geometry_path or _NO_DOCUMENT,
    ):
        return bank_round(session_dir, **kwargs)


def _reopen(round_dir: Path) -> BankedRecordStore:
    """The store a banked round was written through."""
    bundle_dir, = (Path(round_dir) / "bundle").iterdir()
    session_id = str(json.loads((bundle_dir / "info.json").read_text())["session_id"])
    return BankedRecordStore(
        evidence=CommissioningEvidenceStore.open(
            bundle_dir, expected_session_id=session_id,
        ),
        capture_session_id=_CAPTURE_SESSION_ID,
    )


def bank_executor_take(root, monkeypatch, *, program=None, raw_record=None, analysis_error=None, pose=None,
                       analysis_fields=None, recording=None, request=None, planned=None):
    """One take through the engine and the capture host: ``planned``, one of
    ``request``'s captures, or else a candidate take at the stop ``pose`` names."""
    program = program or build_verify_program(2500, sweep_s=1.5, gain_db=-30, leading_pilot_gains_db=(-24, -14))
    raw_record = raw_record or {}
    calibration_root = root / "calibration"
    calibration = store_calibration(text="20 -1\n1000 1\n20000 0\n", provider="minidsp",
        model="minidsp_umik2", label="miniDSP UMIK-2", source="fixture", root=calibration_root,
        sign_convention="correction")
    with monkeypatch.context() as patch:
        patch.setenv("JASPER_CORRECTION_CALIBRATION_DIR", str(calibration_root))
        if recording is None:
            analysis = replace({"measure": _measure_analysis, "check": _check_analysis}.get(
                program.phase, _verify_analysis)(program), **(analysis_fields or {}))
            def analyzed(*args, **kwargs):
                if analysis_error is not None:
                    raise analysis_error
                return analysis
            patch.setattr("jasper.audio_measurement.program_analysis.analyze_program_capture", analyzed)
            patch.setattr("jasper.web.correction_crossover_v2_evidence.bass_evidence", lambda *_args: None)
            patch.setattr("jasper.web.correction_crossover_v2_evidence.distortion_evidence", lambda *_args: None)
        info = open_bundle(mono_output_topology(), calibration_id="", sessions_dir=root / "sessions")
        store = CommissioningEvidenceStore.open(Path(info["bundle_dir"]), expected_session_id=info["session_id"])
        manifest = RunManifest("executor", BankedRecordStore(store, "executor"))
        stated = dict(pose or {})
        purpose = stated.pop("purpose", "speaker")
        stop = planned.stop if planned else angle_capture.AngleStop(
            Pose(0, 0, **stated), angle_capture.REGIME_SUMMED, candidate_id="speaker-candidate", purpose=purpose)
        request = request or angle_capture.AngleCaptureRequest(stops=(stop,), candidates=(stop.candidate_id,))
        spec = planned.spec if planned else MeasureSpec(kind="candidate", graph_scope="candidate",
                                                        candidate_id=stop.candidate_id, program_phase=program.phase)
        samples = np.zeros(32, dtype=np.int32) if recording is None else recording
        answer = replace(mint_wired_answer(
            WiredRecording(chunks=(np.column_stack((samples, np.zeros_like(samples))).astype("<i4").tobytes(),),
                           frames=len(samples), gap_count=0, gap_frames=0, truncated=False,
                           sample_rate_hz=48000, channels=2),
            device=WiredMicDevice(card_id="UMIK2", card_index=2, usb_id="2752:002b",
                                  model_key="minidsp_umik2", model_label="miniDSP UMIK-2"),
            setup={"calibration": {"mode": "stored", "calibration_id": calibration.calibration_id,
                                    "model": calibration.model}}), program=program.to_dict())
        answer = place_wired_answer(store.bundle_dir, answer, group=program.phase)
        provenance = CaptureProvenanceRecorder()

        def take_answer():
            provenance.record(CaptureProvenance(graph_kind="tuning_measurement", graph_fingerprint="played",
                session_volume_db=-20.0, stimulus_wav_sha256="a" * 64, stimulus_peak_dbfs=-20.0))
            return answer
        capture = SimpleNamespace(take_answer=take_answer, bundle_dir=store.bundle_dir)
        conductor = (_conductor(FakeSeams(), index_phase_map={1: program.phase}) if recording is None else
                     _conductor(FakeSeams(), index_phase_map={1: PHASE_LATERAL},
                                lateral_prompts=(angle_capture.resolve_request(request)[0].prompt,)))
        refs: dict[str, Any] = {}
        conductor.analyze = bind_production_analyze(meta=refs)
        seams = TwinSeams(play=FakePlay(wav_path=answer.wav_path))

        def assessor(*_args, **_kwargs):
            return TakeVerdict(True)

        def bound(run):
            records = CapturedRecordStore(run, capture)
            analyze, _ = bind_plan_analysis(conductor, records, manifest=run, evidence=refs, provenance=provenance)
            return SimpleNamespace(bank=lambda record: records.bank({**record, **raw_record})), analyze

        async def bank():
            records, analyze = bound(manifest)
            await run_plan(replace(request, level=angle_capture.LevelPolicy(level_db=-20)),
                           door=twin_door(replace(seams, records=records), session_id=manifest.run_id),
                           manifest=manifest, analyze=analyze,
                           captures=(PlanCapture(stop, spec),), assessor=assessor,
                           aborts={Exception: "internal_error"})
            assert manifest.status == ("partial" if analysis_error is not None else "complete")
            _, record_id = manifest.pending
            return json.loads((store.bundle_dir / EVIDENCE_ROOT / "artifacts" / record_id).read_text())
        return asyncio.run(bank())


def located_calls(round_dir: Path, *, set_id: str | None = None) -> list[dict[str, Any]]:
    """Each call :func:`round_calls` fills on a round, with ``out``: where its artifact lies
    beside the round, or ``None`` for a call that writes none."""
    inputs = round_inputs(round_dir)
    manifest = with_records(inputs.session_dir, read_run_manifest(inputs), disclose=True)
    return [{**call, "out": default_out(inputs, round_dir, call["artifact"]) if call["artifact"] else None}
            for call in round_calls(round_dir, manifest, set_id=set_id)]
