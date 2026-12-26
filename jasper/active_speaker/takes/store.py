# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Route raw records and the live run manifest into a commissioning bundle.

Raw evidence is write-once; the manifest is an atomic snapshot. Record ids are
store-relative paths (ADR-0198). Store errors propagate to the host.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from typing import Any, Callable, Mapping

from jasper.active_speaker.plan.vocabulary import MEASURE_KIND_KEY, MEASURE_KINDS, POSITION_EVIDENCE_KIND
from jasper.active_speaker.takes.evidence_store import CommissioningEvidenceStore
from jasper.active_speaker.takes.manifest import RUN_MANIFEST_FILENAME, RUN_MANIFEST_KIND
from jasper.active_speaker.tune.apply.restore_wait import resilient_restore
from jasper.active_speaker.tune.candidate import CANDIDATE_KIND, MeasuredCrossoverCandidate
from jasper.audio_measurement.bundles import record_artifact
from jasper.platform.log_event import log_event

logger = logging.getLogger(__name__)

_SCHEMA_VERSION = 4
#: The keys the STORE owns on an enveloped record. A record that arrives
#: carrying one is refused rather than overwritten.
_ENVELOPE_KEYS = ("schema_version", "capture_session_id")


@dataclass(frozen=True)
class _Route:
    """Path, envelope and publication policy for one artifact kind."""

    relative_path: Callable[[str, Mapping[str, Any]], str]
    enveloped: bool
    live: bool = False
    verify: Callable[[Mapping[str, Any], Mapping[str, Any]], None] | None = None


def _round_dir(capture_session_id: str) -> str:
    return f"crossover_v2/{capture_session_id}"


def _verify_candidate(
    written: Mapping[str, Any], reopened: Mapping[str, Any],
) -> None:
    """A candidate must survive exact reopen."""
    if MeasuredCrossoverCandidate.from_mapping(
        reopened
    ).fingerprint != written.get("fingerprint"):
        raise RuntimeError("published measured candidate changed on exact readback")


def _take_path(capture_session_id: str, record: Mapping[str, Any]) -> str:
    """``take_id`` is REQUIRED and never re-minted here: a geometry retake
    reuses its position id, so two takes would collide on one path."""
    take_id = str(record.get("take_id") or "")
    if not take_id:
        raise ValueError("a banked take needs take_id")
    return f"{_round_dir(capture_session_id)}/positions/{take_id}.json"


#: By a record's own ``kind``. A take names its MEASUREMENT kind; the store
#: supplies its artifact kind.
_ROUTES: dict[str, _Route] = {
    RUN_MANIFEST_KIND: _Route(
        lambda capture, _r: f"{_round_dir(capture)}/{RUN_MANIFEST_FILENAME}",
        enveloped=False, live=True,
    ),
    **dict.fromkeys(MEASURE_KINDS, _Route(_take_path, enveloped=True)),
    CANDIDATE_KIND: _Route(
        lambda capture, _r: f"{_round_dir(capture)}/candidate.json",
        enveloped=False,
        verify=_verify_candidate,
    ),
}


@dataclass(frozen=True)
class BankedRecordStore:
    """:class:`~jasper.active_speaker.capture.seams.RecordStore` over the evidence bundle.

    Keyed on ``capture_session_id``, not the bundle id: every reader globs
    ``evidence/v1/artifacts/crossover_v2/{capture}/…`` and
    ``takes.round_inputs.round_artifact_dir`` reports that directory's name AS the
    capture id.
    """

    evidence: CommissioningEvidenceStore
    capture_session_id: str

    async def bank(self, record: Mapping[str, Any]) -> str:
        """Publish a raw record once, or atomically update the run manifest."""
        kind = str(record.get("kind") or "")
        route = _ROUTES.get(kind)
        if route is None:
            raise ValueError(f"no banked artifact kind for record {kind!r}")
        relative = route.relative_path(self.capture_session_id, record)
        payload = self._enveloped(record) if route.enveloped else dict(record)
        size = await resilient_restore(asyncio.to_thread(self._publish, relative, payload, route))
        log_event(logger, "active_speaker.record_banked", kind=payload["kind"], path=relative,
                  live=route.live, bytes=size)
        return relative

    def _enveloped(self, record: Mapping[str, Any]) -> dict[str, Any]:
        owned = [key for key in _ENVELOPE_KEYS if key in record]
        if owned:
            raise ValueError(f"a banked take must not carry {owned}: the store writes those")
        return {
            **record,
            "schema_version": _SCHEMA_VERSION,
            "kind": POSITION_EVIDENCE_KIND,
            "capture_session_id": self.capture_session_id,
            MEASURE_KIND_KEY: record["kind"],
        }

    def _publish(
        self, relative: str, payload: Mapping[str, Any], route: _Route,
    ) -> int:
        if route.live:
            return self.evidence.write_live(relative, payload)
        artifact = self.evidence.publish_json_artifact(relative, payload)
        if route.enveloped and payload.get("wav_path"):
            record_artifact(
                self.evidence.bundle_dir, artifact.relative_path,
                kind=POSITION_EVIDENCE_KIND, dependencies=(str(payload["wav_path"]),),
            )
        if route.verify is not None:
            # The PAYLOAD, not the record it came from: a route's verify asks
            # whether what was written comes back, and the store owns keys the
            # caller supplied.
            route.verify(payload, self.evidence.reopen_json_artifact(artifact))
        return artifact.byte_size
