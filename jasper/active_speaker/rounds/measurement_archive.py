# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Read saved speaker measurements into the neutral frequency-view model: a bundle's banked take records and the
identity its ``info.json`` states.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from jasper.active_speaker.rounds.measurement_document import frequency_run_from_documents
from jasper.active_speaker.takes import bundle as takes_bundle
from jasper.active_speaker.takes.banked_analysis import banked_document
from jasper.active_speaker.takes.index import Measurement, has_banked_take, measurement_documents
from jasper.audio_measurement.charts.frequency_view import FrequencyRun
from jasper.audio_measurement.evidence_reasons import TAKE_CURVES_NOT_BANKED, unavailable
from jasper.platform.json_fields import as_mapping


@dataclass(frozen=True)
class ArchivedMeasurement:
    id: str
    bundle_dir: Path
    started_at: Any = None
    state: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {"id": self.id, "started_at": self.started_at, "state": self.state}


def list_measurements(sessions_dir: Path) -> tuple[ArchivedMeasurement, ...]:
    runs = []
    for entry in takes_bundle.list_bundles(sessions_dir):
        run_id = str(entry.get("session_id") or "")
        bundle_dir = Path(str(entry.get("bundle_dir") or ""))
        if not run_id or not has_banked_take(bundle_dir):
            continue
        runs.append(ArchivedMeasurement(
            id=run_id,
            bundle_dir=bundle_dir,
            started_at=entry.get("started_at"),
            state=str(entry.get("state") or "") or None,
        ))
    return tuple(runs)


def _bundle_identity(bundle_dir: Path) -> dict[str, Any]:
    try:
        info = json.loads((bundle_dir / "info.json").read_text())
    except (OSError, ValueError):
        return {}
    fingerprints = as_mapping(as_mapping(info).get("fingerprints"))
    return {
        "topology_id": fingerprints.get("topology_id"),
        "topology_fingerprint": fingerprints.get("topology_fingerprint"),
        "build_sha": fingerprints.get("build_sha"),
    }


def _mic_calibration_id(records: Iterable[Mapping[str, Any]]) -> str | None:
    """The calibrations the run's takes applied, each once, else ``None``. The mic
    is chosen after the bundle opens, so only the takes name it."""

    calibrations = (as_mapping(record.get("capture_calibration")) for record in records)
    ids = {c["calibration_id"] for c in calibrations if c.get("applied") is True and c.get("calibration_id")}
    return ", ".join(sorted(ids)) or None


def load_measurement(
    run: ArchivedMeasurement, *, documents: Iterable[tuple[Measurement, Mapping[str, Any]]] | None = None,
) -> FrequencyRun:
    """Load one archive entry from its banked take records, or from ``documents``
    when the caller already read them (:func:`measurement_documents`)."""

    records = [document for _, document in (
        measurement_documents(run.bundle_dir) if documents is None else documents)]
    direct = frequency_run_from_documents(
        run_id=run.id,
        documents=[banked_document(record) for record in records],
        started_at=run.started_at,
        state=run.state,
    )
    metadata = {**direct.metadata, **_bundle_identity(run.bundle_dir),
                "mic_calibration_id": _mic_calibration_id(records)}
    if not direct.series:
        # A run with no curve says why instead of drawing nothing (ADR-0373).
        metadata["curves"] = unavailable(TAKE_CURVES_NOT_BANKED)
    return replace(direct, metadata=metadata)
