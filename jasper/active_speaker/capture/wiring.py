# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The engine's binder and its play-seam plumbing. No ``jasper.web`` import may
enter this module: ``analyze`` and ``recommend`` are LLM-over-SSH surfaces
(ADR-0188 §4), which must not pull the web host in."""

from __future__ import annotations

import asyncio
import hashlib
import io
import logging
from dataclasses import replace
from functools import partial
from itertools import count
from pathlib import Path
from typing import TYPE_CHECKING, Any, Awaitable, Callable, Mapping, Sequence

from jasper.active_speaker.capture.playback import ProgramPlaybackError
from jasper.active_speaker.capture.playback_transaction import PlaybackTransaction
from jasper.active_speaker.capture.program_transaction import (
    Compose, ProgramForStimulus, ProgramPlaybackTransaction, StimulusCapture, playback_observer,
)
from jasper.active_speaker.capture.seams import EngineSeams, VolumeClaim
from jasper.active_speaker.declaration.driver_fields import MeasurementGraphRefused
from jasper.active_speaker.declaration.driver_targets import active_driver_targets
from jasper.active_speaker.graph.output_contract import bass_extension_output_indexes, classify_output_contract
from jasper.active_speaker.graph.running_graph import ActiveCommissioningAdmissionError, running_graph_fingerprint
from jasper.active_speaker.plan.phases import PHASE_CHECK
from jasper.active_speaker.plan.spec import GRAPH_SCOPE_DRIVERS
from jasper.active_speaker.takes.manifest import RecordStore
from jasper.bass_extension.dynamic import dynamic_bass_gain_reserve_db
from jasper.camilla.client import CamillaConfigRejected
from jasper.output.speaker_layout import measurement_target_id
from jasper.platform.log_event import log_event

if TYPE_CHECKING:  # pragma: no cover - typing only
    from jasper.audio_measurement.stimulus.program import ExcitationProgram, RoleBand

logger = logging.getLogger(__name__)


def bass_reserve_db(topology: Any, evidence: Mapping[str, Any] | None, targets: Sequence[str]) -> dict[str, float]:
    """The dynamic bass boost a take's graph keeps on each of ``targets`` that is a bass
    output, dB: what admission charges there before it admits a segment (ADR-0359)."""
    descriptor = (evidence or {}).get("bass_extension") or {}
    if not descriptor:
        return {}
    channels = bass_extension_output_indexes(classify_output_contract(topology))
    bass = {measurement_target_id(target["role"], target.get("output_variant", "primary"))
            for target in active_driver_targets(topology) if target["output_index"] in channels}
    reserve = dynamic_bass_gain_reserve_db(descriptor)
    return {target: reserve for target in targets if target in bass}


def bind_engine_seams(
    *,
    session_graph: Any,
    records: RecordStore,
    volume_claim: VolumeClaim,
    session_volume_plan: Any,
    compose_stimulus: Compose,
    capture_stimulus: StimulusCapture,
) -> EngineSeams:
    play: PlaybackTransaction = ProgramPlaybackTransaction(
        compose=compose_stimulus,
        session_volume_plan=session_volume_plan,
        capture=capture_stimulus,
    )
    return EngineSeams(
        graph=session_graph,
        volume=volume_claim,
        records=records,
        play=play,
    )


async def confirm_graph_is_live(cam: Any, submitted_yaml: str) -> None:
    """Prove the graph CamillaDSP is running is the one just submitted.

    Submitted TEXT cannot be compared against ``GetConfig``: a readback is a
    default-filled, normalized SUPERSET, so ``ReadConfig`` canonicalizes first
    and strict equality applies to that. A read-only probe on CamillaDSP 4.1.3
    measured ``ReadConfig`` output equal to the ``GetConfig`` readback for
    identical content; the ``SetConfig`` round trip itself was not measured.
    """

    try:
        normalized = await cam.normalize_config_raw(submitted_yaml, best_effort=False)
        if not isinstance(normalized, str):
            raise CamillaConfigRejected("normalization returned no config")
    except CamillaConfigRejected as exc:
        raise ProgramPlaybackError("program graph normalization failed") from exc
    try:
        matched = running_graph_fingerprint(
            await cam.get_active_config_raw(best_effort=False)
        ) == running_graph_fingerprint(normalized)
    except ActiveCommissioningAdmissionError as exc:
        raise ProgramPlaybackError("program graph readback is invalid") from exc
    if not matched:
        raise ProgramPlaybackError("program graph load was not confirmed")


def bind_program_playback_seams(
    cam: Any,
    *,
    artifact: Any,
    program: "ExcitationProgram",
    wav_path: str,
    topology: Any,
    safety_profile: Mapping[str, Any],
    role_targets: Mapping[str, str],
    session_volume_db: float,
    timeout_s: float = 60.0,
    graph_yaml: str,
    summed: bool = False,
    graph_evidence: Mapping[str, Any] | None = None,
    phase: str = "",
    before_play: Callable[[Any, Any, str], Awaitable[None]] | None = None,
    side: str = "",
) -> dict[str, Any]:
    """The CamillaController-backed seams :func:`play_program` takes as keywords.

    ``writer_lock`` is held across the play so no other DSP writer can replace the
    measurement graph mid-capture. ``readmit`` reads the WAV once and admits those
    bytes rather than the composed program; ``play_wav`` plays only bytes an allowed
    admission read.
    """
    from jasper.active_speaker.capture.admission import (  # lazy: test_crossover_v2_program_transaction patches capture.admission
        readmit_program_from_wav, readmit_summed_program_from_wav,
    )
    from jasper.active_speaker.capture.playback import (  # lazy: test_crossover_v2_program_transaction patches capture.playback
        verified_program_aplay,
    )
    from jasper.camilla.apply import (  # lazy: test_crossover_v2_program_transaction patches camilla.apply.dsp_writer_lock
        dsp_writer_lock,
    )

    if not graph_yaml:
        raise ValueError("playback requires its installed measurement graph")

    admitted: bytes | None = None

    async def _play_wav() -> Any:
        wav = admitted
        if wav is None:
            raise ProgramPlaybackError("program bytes were not admitted")
        await confirm_graph_is_live(cam, graph_yaml)
        if before_play is not None:
            await before_play(program, artifact, phase or program.phase)
        play = partial(verified_program_aplay, wav, wav_path, timeout_s=timeout_s)
        observer = playback_observer.get()
        return await observer(program, play) if observer else await play()

    def _admit() -> tuple[bytes, Any]:
        wav = Path(wav_path).read_bytes()
        # Capture provenance records ``artifact.sha256`` as the stimulus played.
        read_sha256 = hashlib.sha256(wav).hexdigest()
        if artifact is not None and read_sha256 != artifact.sha256:
            log_event(
                logger, "active_speaker.program_playback", level=logging.WARNING,
                result="refused", reason="wav_identity_mismatch", stimulus_id=program.stimulus_id,
                recorded_sha256=artifact.sha256[:12], read_sha256=read_sha256[:12],
            )
            raise ProgramPlaybackError("program WAV bytes differ from their recorded identity")
        arguments = dict(
            topology=topology,
            safety_profile=safety_profile,
            role_targets=role_targets,
            session_volume_db=session_volume_db,
            side=side,
        )
        if not summed:
            return wav, readmit_program_from_wav(program, io.BytesIO(wav), graph_yaml=graph_yaml, **arguments)
        return wav, readmit_summed_program_from_wav(
            program, io.BytesIO(wav),
            graph_yaml=graph_yaml, graph_evidence=graph_evidence, **arguments,
        )

    async def _readmit() -> Any:
        nonlocal admitted
        admitted = None
        wav, admission = await asyncio.to_thread(_admit)
        admitted = wav if admission.allowed else None
        return admission

    return {
        "play_wav": _play_wav,
        "readmit": _readmit,
        "writer_lock": lambda: dsp_writer_lock(source="crossover_v2_program"),
    }


def bind_program_composer(
    *,
    program_for_spec: Callable[[Any, float | None], "ExcitationProgram"],
    store: Any,
    capture_session_id: str,
    cam_factory: Callable[[], Any],
    topology: Any,
    safety_profile: Mapping[str, Any],
    role_targets: Mapping[str, str],
    before_play: Callable[[Any, Any, Any, str], Awaitable[None]] | None = None,
    graph_yaml: Callable[[], str],
    level_reference_yaml: str | None,
    roles: Sequence[RoleBand],
    graph_evidence_for_spec: Callable[[Any], Mapping[str, Any]] | None = None,
) -> Compose:
    """Render each take once and bind admission, locked graph proof and playback.
    ``graph_yaml`` supplies the installed graph; ``before_play`` runs after its live
    proof, inside the same writer lock."""
    from jasper.audio_measurement.stimulus.program import (  # lazy: test_crossover_v2_measurement_volume_drift patches write_program_wav
        write_program_wav,
    )

    ordinals = count()
    bundle_dir = Path(store.bundle_dir)

    async def compose(*, spec: Any, level_db: float) -> ProgramForStimulus:
        expected_graph = graph_yaml()
        if not expected_graph:
            raise ValueError("playback has no installed measurement graph")
        from jasper.active_speaker.graph.static_gain import scope_gains_db  # lazy: numerical analysis at composition
        from jasper.active_speaker.graph.transfer import GraphTransferError  # lazy: numerical analysis at composition

        try:
            gains = (None if level_reference_yaml is None else {} if spec.graph_scope == "candidate" else scope_gains_db(
                expected_graph, level_reference_yaml, roles, topology=topology))
        except GraphTransferError as exc:
            raise MeasurementGraphRefused("measurement_scope_gain_unavailable", str(exc)) from exc
        evidence = graph_evidence_for_spec(spec) if graph_evidence_for_spec else None
        spec = replace(spec, scope_gains_db=gains, **({"bass_reserve_db": bass_reserve_db(
            topology, evidence, spec.branch_target_ids)} if spec.branch_levels_dbfs else {}))
        program = program_for_spec(spec, spec.level_dbfs)
        phase = spec.program_phase or program.phase
        if phase == PHASE_CHECK or spec.graph_scope != GRAPH_SCOPE_DRIVERS:
            log_event(logger, "active_speaker.scope_level", scope=spec.graph_scope, phase=phase, scope_gains_db=gains)
        wav_rel = (
            f"crossover_v2/{capture_session_id}/"
            f"{phase}_{next(ordinals):02d}_program.wav"
        )
        wav_path = bundle_dir / wav_rel

        def render() -> Any:
            wav_path.parent.mkdir(parents=True, exist_ok=True)
            write_program_wav(str(wav_path), program)
            return store.identify_artifact(wav_rel)

        artifact = await asyncio.to_thread(render)
        return ProgramForStimulus(program, bind_program_playback_seams(
            cam_factory(), artifact=artifact,
            program=program, wav_path=str(wav_path),
            topology=topology, safety_profile=safety_profile,
            role_targets=role_targets, session_volume_db=level_db,
            graph_yaml=expected_graph, summed=spec.graph_scope != GRAPH_SCOPE_DRIVERS,
            graph_evidence=evidence,
            phase=phase, before_play=partial(before_play, spec) if before_play else None,
            side=spec.side,
        ))

    return compose
