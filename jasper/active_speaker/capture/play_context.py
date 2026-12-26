# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Acoustic context one capture's stimulus actually played under, banked with its take.

A measurement graph loads INLINE via ``SetConfig``, which leaves ``config_file_path`` unchanged, so
``graph.config_path`` can mislabel the graph actually running. A failed guarded read nulls its field and joins one
WARN ``event=active_speaker.capture_provenance``.
"""

from __future__ import annotations

import logging
import threading
from dataclasses import dataclass
from typing import Any, Callable, Mapping

from jasper.active_speaker.graph.running_graph import parse_running_graph
from jasper.audio_measurement.evidence_identity import json_fingerprint
from jasper.camilla.volume_latch import fader_matches
from jasper.platform.log_event import log_event

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class CaptureProvenance:
    graph_kind: str
    main_volume_db: float | None = None
    session_volume_db: float | None = None
    graph_config_path: str | None = None
    graph_fingerprint: str | None = None
    stimulus_id: str | None = None
    stimulus_phase: str | None = None
    stimulus_wav_sha256: str | None = None
    stimulus_peak_dbfs: float | None = None
    graph_config: Mapping[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "main_volume_db": self.main_volume_db,
            "session_volume_db": self.session_volume_db,
            "graph": {
                "kind": self.graph_kind,
                "config_path": self.graph_config_path,
                "fingerprint": self.graph_fingerprint,
                **({"config": dict(self.graph_config)} if self.graph_config is not None else {}),
            },
            "stimulus": {
                "stimulus_id": self.stimulus_id,
                "phase": self.stimulus_phase,
                "wav_sha256": self.stimulus_wav_sha256,
                "peak_dbfs": self.stimulus_peak_dbfs,
            },
        }


class CaptureProvenanceRecorder:
    """One-capture handoff, play seam to retention seam. :meth:`take` CONSUMES: a second read with no play between
    gets ``None``, never stale provenance.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._pending: CaptureProvenance | None = None

    def record(self, provenance: CaptureProvenance) -> None:
        with self._lock:
            self._pending = provenance

    def take(self) -> CaptureProvenance | None:
        with self._lock:
            pending, self._pending = self._pending, None
        return pending


def volume_fields_agree(provenance: CaptureProvenance) -> bool:
    """``main_volume_db`` is within ``SessionVolumePlan.open``'s tolerance of ``session_volume_db``, or no session
    volume is declared. A ``None`` ``main_volume_db`` against a declared volume IS a disagreement (#2925).
    """
    if provenance.session_volume_db is None:
        return True
    return fader_matches(provenance.main_volume_db, provenance.session_volume_db)


#: Concrete types a guarded read may swallow; an unlisted type falls through to
#: ``record_capture_provenance``'s blind belt.
_READ_ERRORS = (OSError, RuntimeError, TypeError, ValueError, AttributeError)


def stimulus_peak_dbfs(program: Any) -> float | None:
    """Loudest stimulus segment's declared digital peak, dBFS: without the courtesy prelude, and with the session
    volume NOT folded in.
    """
    segments = program.stimulus_segments()
    peaks = [float(segment.gain_db) for segment in segments]
    return max(peaks) if peaks else None


async def record_capture_provenance(
    recorder: CaptureProvenanceRecorder | None,
    *,
    open_cam: Callable[[], Any],
    graph_kind: str,
    program: Any,
    phase: str,
    artifact: Any = None,
    read_volume_plan: Callable[[], Any] | None = None,
) -> None:
    """Observe, and hand the result to ``recorder``; it must never break a capture, so it is deliberately BLIND to
    ``Exception``, while ``BaseException`` still propagates (a cancelled measurement stays cancelled).
    ``open_cam``/``read_volume_plan`` are ZERO-ARGUMENT RESOLVERS so obtaining them also happens inside the try.
    """
    if recorder is None:
        return
    try:
        cam = open_cam()
        volume_plan = read_volume_plan() if read_volume_plan is not None else None
        recorder.record(
            await observe_capture_provenance(
                cam=cam,
                graph_kind=graph_kind,
                program=program,
                phase=phase,
                artifact=artifact,
                volume_plan=volume_plan,
            )
        )
    except Exception:  # noqa: BLE001 - see the docstring: blind is the contract
        log_event(
            logger,
            "active_speaker.capture_provenance",
            level=logging.WARNING,
            result="failed",
            graph_kind=graph_kind,
            exc_info=True,
        )


async def observe_capture_provenance(
    *,
    cam: Any,
    graph_kind: str,
    program: Any,
    phase: str,
    artifact: Any = None,
    volume_plan: Any = None,
) -> CaptureProvenance:
    """Read the live context for the stimulus about to play. For a program, call it AFTER the routing graph loads,
    inside the same writer lock: ``get_active_config_raw`` still answers the applied graph until the load lands.
    """
    unreadable: list[str] = []

    async def probe(name: str, read: Any) -> Any:
        """One live read; a raise or a ``None`` both mean "could not read"."""
        try:
            value = await read()
        except _READ_ERRORS:
            unreadable.append(name)
            return None
        if value is None:
            unreadable.append(name)
        return value

    main_volume_db = await probe(
        "main_volume_db", lambda: cam.get_volume_db(best_effort=True)
    )
    config_path = await probe(
        "graph.config_path", lambda: cam.get_config_file_path(best_effort=True)
    )

    async def read_graph() -> Any:
        return parse_running_graph(
            await cam.get_active_config_raw(best_effort=True)
        )

    graph = await probe("graph.fingerprint", read_graph)

    # NOT a probe: None here is an answer (no session volume open).
    session_volume_db: float | None = None
    if volume_plan is not None:
        try:
            session_volume_db = volume_plan.measurement_volume_db
        except _READ_ERRORS:
            unreadable.append("session_volume_db")

    # ``phase`` is the CAPTURE's phase, passed in, never ``program.phase`` (one composed
    # object can answer for several phases).
    stimulus_id: str | None = None
    peak_dbfs: float | None = None
    try:
        stimulus_id = str(program.stimulus_id)
    except _READ_ERRORS:
        unreadable.append("stimulus.stimulus_id")
    try:
        peak_dbfs = stimulus_peak_dbfs(program)
    except _READ_ERRORS:
        unreadable.append("stimulus.peak_dbfs")

    sha = getattr(artifact, "sha256", None)
    wav_sha256 = sha if isinstance(sha, str) and sha else None

    if unreadable:
        log_event(
            logger,
            "active_speaker.capture_provenance",
            level=logging.WARNING,
            result="incomplete",
            graph_kind=graph_kind,
            unreadable=",".join(unreadable),
        )
    observed = CaptureProvenance(
        graph_kind=graph_kind,
        main_volume_db=main_volume_db,
        session_volume_db=session_volume_db,
        graph_config_path=config_path,
        graph_fingerprint=json_fingerprint(graph) if graph is not None else None,
        graph_config=graph,
        stimulus_id=stimulus_id,
        stimulus_phase=phase,
        stimulus_wav_sha256=wav_sha256,
        stimulus_peak_dbfs=peak_dbfs,
    )
    if not volume_fields_agree(observed):
        # Two reads of the fader can disagree with no other sign (#2925).
        log_event(
            logger,
            "active_speaker.capture_provenance",
            level=logging.WARNING,
            result="volume_disagreement",
            graph_kind=graph_kind,
            phase=phase,
            # repr, not a float format: a value here may not be numeric.
            main_volume_db=repr(main_volume_db),
            session_volume_db=repr(session_volume_db),
        )
    return observed
