# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Read exact candidate references, discover candidates, or publish authored tunes.

Candidate integrity belongs to MeasuredCrossoverCandidate.from_mapping.
"""

from __future__ import annotations

import json
import logging
import os
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterator, Mapping

from jasper.active_speaker import state_paths
from jasper.platform.id_prefix import ID_AMBIGUOUS, ambiguity, ids_named
from jasper.platform.log_event import log_event

logger = logging.getLogger(__name__)

#: Published candidate artifact path, relative to bundle root. First ``*`` is the bundle
#: id (``bundles.open_bundle``'s 12-hex session id); second is the MINTING capture session
#: id -- distinct namespaces, do not conflate.
CANDIDATE_ARTIFACT_GLOB = "*/evidence/v1/artifacts/crossover_v2/*/candidate.json"

#: Largest candidate.json this reader will parse (input ceiling, not a contract -- the
#: publisher's own artifact budget is smaller).
MAX_CANDIDATE_BYTES = 4 * 1024 * 1024


class CandidateBankRefusal(LookupError):
    """No single trustworthy banked candidate answers this fingerprint. Carries a machine
    ``code`` so a door can map it without parsing prose, and its structured ``evidence``.
    """

    def __init__(self, code: str, detail: str, *, evidence: Mapping[str, Any] | None = None) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail
        self.evidence = dict(evidence or {})


@dataclass(frozen=True)
class BankedCandidate:
    """One banked candidate plus the identity needed to re-open it later. ``bundle_session_id``
    and ``capture_session_id`` together are the ONLY way back to this artifact.
    """

    candidate: Any
    bundle_session_id: str
    capture_session_id: str
    path: Path

    @property
    def fingerprint(self) -> str:
        return str(self.candidate.fingerprint)


def _directories(root: Path) -> Iterator[Path]:
    try:
        with os.scandir(root) as entries:
            for entry in entries:
                if entry.is_dir():
                    yield Path(entry.path)
    except OSError:
        return


def _iter_candidate_paths(root: Path) -> Iterator[Path]:
    for store in _candidate_roots(root):
        for directory in _directories(store):
            yield from directory.glob(CANDIDATE_ARTIFACT_GLOB.split("/", 1)[1])
            nested = directory if directory.name == "bundle" else directory / "bundle"
            for bundle in _directories(nested):
                yield from bundle.glob(CANDIDATE_ARTIFACT_GLOB.split("/", 1)[1])


def _bank_root(root: Path | None) -> Path:
    """Where the bank IS, defaulting to the on-box bundle store both readers scan."""
    from jasper.active_speaker.bundles import sessions_dir  # lazy: import cost — jasper-control loads this module

    return Path(root) if root is not None else sessions_dir()


def _candidate_roots(root: Path) -> tuple[Path, ...]:
    from jasper.active_speaker.bundles import DEFAULT_SESSIONS_DIR  # lazy: keep discovery imports cheap

    campaigns = state_paths.DEFAULT_CAMPAIGN_ROOT.name
    root = Path(root)
    paired = {
        DEFAULT_SESSIONS_DIR.name: campaigns,
        campaigns: DEFAULT_SESSIONS_DIR.name,
    }.get(root.name)
    if root == _bank_root(None):
        paired = campaigns
    return (root, root.parent / paired) if paired else (root,)


def load_applied_candidate(
    fingerprint: str, *, applied_profile: Mapping[str, Any],
) -> BankedCandidate:
    """Read and verify the selected artifact without discovery or migration."""
    path = applied_profile.get("candidate_artifact_path")
    if path and (applied_profile.get("source") or {}).get("measured_candidate_fingerprint") == fingerprint:
        candidate = load_candidate_artifact(Path(path))
        if candidate is not None and candidate.fingerprint == fingerprint:
            bundle_id, capture_id = _identity_from_path(Path(path))
            return BankedCandidate(candidate, bundle_id, capture_id, Path(path))
    raise CandidateBankRefusal("composition_saved_tune_unavailable", "the applied candidate artifact is unavailable")


def banked_candidates(*, root: Path | None = None) -> list[BankedCandidate]:
    """Every banked tune that loads, one per fingerprint, newest first: the same full scan
    :func:`find_banked_candidate` resolves a base over. Raises ``OSError`` when a store
    exists but cannot be read, so an unreadable bank never reads as an empty one."""
    bank_root = _bank_root(root)
    for store in _candidate_roots(bank_root):
        try:
            os.scandir(store).close()
        except FileNotFoundError:
            continue
    found: dict[str, BankedCandidate] = {}
    for path in _iter_candidate_paths(bank_root):
        for row in _verified_candidates([path]):
            found.setdefault(row.fingerprint, row)

    def modified(row: BankedCandidate) -> float:
        try:
            return row.path.stat().st_mtime
        except OSError:
            return 0.0
    return sorted(found.values(), key=modified, reverse=True)


def _verified_candidates(paths: list[Path]) -> list[BankedCandidate]:
    """Those of ``paths`` that parse, verify, and resolve both halves of an identity."""
    found: list[BankedCandidate] = []
    for path in paths:
        candidate = load_candidate_artifact(path)
        if candidate is None:
            continue
        bundle_session_id, capture_session_id = _identity_from_path(path)
        if not bundle_session_id or not capture_session_id:
            continue
        found.append(
            BankedCandidate(
                candidate=candidate,
                bundle_session_id=bundle_session_id,
                capture_session_id=capture_session_id,
                path=path,
            )
        )
    return found


def bank_candidate(
    candidate: Any, *, find_candidate: Callable[[str], BankedCandidate] | None = None,
) -> BankedCandidate:
    """Resolve or publish a candidate before preparing an apply record."""
    try:
        return (find_candidate or find_banked_candidate)(candidate.fingerprint)
    except CandidateBankRefusal as exc:
        if exc.code != "not_found":
            raise
        return publish_authored_candidate(candidate)


def publish_authored_candidate(candidate: Any, *, root: Path | None = None) -> BankedCandidate:
    """Publish an idempotent authored bundle; do not open or abandon a capture."""
    from jasper.active_speaker.bundles import (  # lazy: candidate bank is used by status before NumPy loads
        BUNDLE_FILE_MODE, BUNDLE_SCHEMA_VERSION,
    )
    from jasper.audio_measurement.bundles import write_json_artifact  # lazy: authoring-only writer

    if candidate.analysis.get("measurement_status") != "unmeasured":
        raise CandidateBankRefusal("authored_status_required", "an authored candidate must be unmeasured")
    bundle_id = f"authored-{candidate.fingerprint}"
    stores = _candidate_roots(_bank_root(root))
    destination = next((store for store in stores if store.name == state_paths.DEFAULT_CAMPAIGN_ROOT.name), stores[0])
    path = destination / CANDIDATE_ARTIFACT_GLOB.replace("*", bundle_id, 1).replace("*", "authored", 1)
    bundle = path.parents[5]
    existing = load_candidate_artifact(path) if path.exists() else None
    if existing is not None:
        if existing.fingerprint != candidate.fingerprint:
            raise CandidateBankRefusal("authored_candidate_conflict", f"cannot reuse {path}")
        return BankedCandidate(existing, bundle_id, "authored", path)
    # A file that no longer loads (an older shape) is rewritten: the path is this candidate's identity.
    info: dict[str, Any] = {
        "bundle_schema_version": BUNDLE_SCHEMA_VERSION,
        "kind": "jts_authored_candidate_bundle",
        "session_id": bundle_id,
        "started_at": time.time(),
        "measurement_status": "unmeasured",
        "purpose": "candidate_composition",
        "verification": None,
    }
    for relative, payload in (("info.json", info), (str(path.relative_to(bundle)), candidate.to_dict())):
        write_json_artifact(
            bundle, relative, payload, kind=payload["kind"],
            schema_version=BUNDLE_SCHEMA_VERSION, file_mode=BUNDLE_FILE_MODE,
        )
    reopened = load_candidate_artifact(path)
    if reopened is None or reopened.fingerprint != candidate.fingerprint:
        raise CandidateBankRefusal("authored_candidate_unreadable", f"cannot reopen {path}")
    return BankedCandidate(reopened, bundle_id, "authored", path)


def _identity_from_path(path: Path) -> tuple[str, str]:
    """``(bundle_session_id, capture_session_id)`` for one artifact path. Positional, not parsed:
    the glob fixes the depth (capture session is the artifact's own directory, bundle is
    five levels above).
    """
    parents = path.parents
    capture_session_id = parents[0].name
    bundle_session_id = parents[5].name if len(parents) > 5 else ""
    return bundle_session_id, capture_session_id


def load_candidate_artifact(path: Path) -> Any | None:
    """Parse and integrity-check one candidate artifact, or ``None`` (unreadable, oversized,
    malformed JSON, or a fingerprint mismatch).
    """
    from jasper.active_speaker.measured_crossover_candidate import (  # lazy: keeps NumPy out of jasper-control
        MeasuredCrossoverCandidate,
        MeasuredCrossoverCandidateError,
    )

    try:
        if path.stat().st_size > MAX_CANDIDATE_BYTES:
            return None
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    try:
        return MeasuredCrossoverCandidate.from_mapping(raw)
    except (MeasuredCrossoverCandidateError, TypeError, ValueError):
        return None


def named_candidate_fingerprint(typed: str, *, root: Path | None = None) -> str:
    """The full fingerprint of the one verified banked candidate that ``typed``
    names (:func:`~jasper.platform.id_prefix.ids_named`), for an edge where an
    id is typed. Refuses ``fingerprint_required``, ``not_found`` or
    :data:`~jasper.platform.id_prefix.ID_AMBIGUOUS`."""
    wanted = str(typed or "").strip()
    if not wanted:
        raise CandidateBankRefusal("fingerprint_required", "a candidate fingerprint is required")
    named = ids_named(wanted, {row.fingerprint for path in _iter_candidate_paths(_bank_root(root))
                               for row in _verified_candidates([path])})
    if len(named) > 1:
        shown = ambiguity(named)
        raise CandidateBankRefusal(
            ID_AMBIGUOUS, f"{wanted} starts {len(named)} banked candidate fingerprints: {', '.join(shown['matches'])}",
            evidence=shown,
        )
    if not named:
        raise CandidateBankRefusal("not_found", f"no banked candidate fingerprint starts {wanted}")
    return named[0]


def find_banked_candidate(
    fingerprint: str, *, root: Path | None = None
) -> BankedCandidate:
    """The one banked candidate with exactly this fingerprint, or a typed
    refusal: ``fingerprint_required`` or ``not_found`` (no artifact both
    matches and verifies). An edge where a fingerprint is typed expands a
    start with :func:`named_candidate_fingerprint` before it calls this.

    Copies that carry the same fingerprint are the same candidate, not an
    ambiguity: the fingerprint hashes every field
    :class:`~.measured_crossover_candidate.MeasuredCrossoverCandidate`
    persists. A campaign-store copy wins, as it does for
    :func:`publish_authored_candidate`: ``bank_round`` copies a bundle there
    under the same identity, and retention deletes only the live copy. The
    log event names each matching lineage once.
    """
    wanted = str(fingerprint or "").strip()
    if not wanted:
        raise CandidateBankRefusal(
            "fingerprint_required", "a candidate fingerprint is required"
        )
    bank_root = _bank_root(root)
    campaign_root = next(
        (store for store in _candidate_roots(bank_root) if store.name == state_paths.DEFAULT_CAMPAIGN_ROOT.name),
        None,
    )

    matches: list[BankedCandidate] = []
    examined = unverified = 0
    for path in _iter_candidate_paths(bank_root):
        rows = _verified_candidates([path])
        if not rows:
            unverified += 1
            continue
        examined += 1
        if rows[0].fingerprint == wanted:
            matches.append(rows[0])
    if not matches:
        raise CandidateBankRefusal(
            "not_found", f"no banked candidate matches ({examined} examined; {unverified} unverified)",
        )

    campaign_copies = [m for m in matches if campaign_root is not None and m.path.is_relative_to(campaign_root)]
    found = (campaign_copies or matches)[-1]
    log_event(
        logger,
        "correction.crossover_v2_banked_candidate_found",
        candidate_fingerprint=found.fingerprint,
        bundle_session_id=found.bundle_session_id,
        capture_session_id=found.capture_session_id,
        examined=examined,
        lineages=",".join(dict.fromkeys(f"{m.bundle_session_id}/{m.capture_session_id}" for m in matches)),
    )
    return found
