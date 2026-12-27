# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Write-once storage for one commissioning session's evidence: canonical JSON under ``evidence/v1/artifacts/``, and
every reopen checks the exact bytes against the artifact's identity. ``info.json`` names the session; the fail-soft
forensic manifest is not evidence authority.
"""

from __future__ import annotations

import errno
import hashlib
import json
import shutil
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Any, Mapping

from jasper.active_speaker.refusals import CrossoverV2Refused
from jasper.active_speaker.takes.bundle import BUNDLE_KIND, ensure_directory_mode, open_bundle, summarize_bundle
from jasper.audio_measurement.bundles import BUNDLE_FILE_MODE, BundleError
from jasper.audio_measurement.evidence_identity import ArtifactIdentity, require_bundle_relative_path
from jasper.output.topology import OutputTopology
from jasper.platform.atomic_io import (
    atomic_write_bytes, atomic_write_json, fsync_directory, read_regular_bytes_nofollow,
)
from jasper.platform.json_fields import canonical_json_bytes

# "v1" is the artifact namespace's on-disk schema version.
EVIDENCE_ROOT = "evidence/v1"
MAX_EVIDENCE_ARTIFACT_BYTES = 5 * 1024 * 1024
# Bound for a read outside ``evidence/v1/artifacts/``: take JSON and ``summed/*.wav`` capture bytes.
MAX_NON_ARTIFACT_READ_BYTES = 32 * 1024 * 1024
# Free space a durable evidence publish must leave behind, as headroom for the run still in progress: open/current
# bundles are retention-protected, so retention alone cannot rescue a filesystem that fills while a run grows.
# Deliberately NOT ``takes.bundle.DEFAULT_SESSIONS_MAX_BYTES``, which answers how much history to keep.
MIN_FREE_SPACE_AFTER_PUBLISH_BYTES = 256 * 1024 * 1024


class CommissioningEvidenceStoreErrorCode(StrEnum):
    INVALID_PATH = "commissioning_evidence_invalid_path"
    WRONG_AUTHORITY = "commissioning_evidence_wrong_authority"
    MISSING = "commissioning_evidence_missing"
    TOO_LARGE = "commissioning_evidence_too_large"
    INSUFFICIENT_SPACE = "commissioning_evidence_insufficient_space"
    INTEGRITY_MISMATCH = "commissioning_evidence_integrity_mismatch"
    MALFORMED = "commissioning_evidence_malformed"
    PATH_CONFLICT = "commissioning_evidence_path_conflict"
    PERSIST_FAILED = "commissioning_evidence_persist_failed"


_Code = CommissioningEvidenceStoreErrorCode


class CommissioningEvidenceStoreError(RuntimeError):
    """One authoritative evidence artifact cannot be trusted or persisted."""

    def __init__(self, code: CommissioningEvidenceStoreErrorCode, detail: str) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail


def _artifact_path(relative_path: str) -> str:
    return f"{EVIDENCE_ROOT}/artifacts/{relative_path}"


def _max_bytes(relative_path: str) -> int:
    return MAX_EVIDENCE_ARTIFACT_BYTES if relative_path.startswith(_artifact_path("")) else MAX_NON_ARTIFACT_READ_BYTES


@dataclass(frozen=True, slots=True)
class CommissioningEvidenceStore:
    """One exact commissioning session's strict evidence repository."""

    bundle_dir: Path
    session_id: str

    @classmethod
    def open(cls, bundle_dir: str | Path, *, expected_session_id: str) -> CommissioningEvidenceStore:
        """Open an existing exact session; never create or repair one."""

        target = Path(bundle_dir)
        try:
            info = summarize_bundle(target)
        except BundleError as exc:
            raise CommissioningEvidenceStoreError(_Code.WRONG_AUTHORITY, f"could not open the session: {exc}") from exc
        if info.get("kind") != BUNDLE_KIND or info.get("session_id") != expected_session_id:
            raise CommissioningEvidenceStoreError(_Code.WRONG_AUTHORITY, "the bundle is not the expected session")
        return cls(target, expected_session_id)

    def _target(self, relative_path: str) -> Path:
        """The file of ``relative_path``, whose parents are real directories of this bundle: a link would let a write
        or a read leave it."""
        try:
            target = self.bundle_dir.resolve(strict=True) / require_bundle_relative_path(relative_path)
            real = target.parent.resolve() == target.parent
        except (OSError, ValueError) as exc:
            raise CommissioningEvidenceStoreError(_Code.INVALID_PATH, f"evidence path is not usable: {exc}") from exc
        if not real:
            raise CommissioningEvidenceStoreError(_Code.INVALID_PATH, "evidence parents must be real directories")
        return target

    def _make_parents(self, target: Path) -> None:
        """Each new directory gets the bundle's mode: the measurement service runs with ``UMask=0077``."""
        root = self.bundle_dir.resolve(strict=True)
        for directory in reversed(target.parents[:len(target.relative_to(root).parts) - 1]):
            created = not directory.exists()
            directory.mkdir(exist_ok=True)
            ensure_directory_mode(directory)
            if created:
                fsync_directory(directory.parent)

    def _read(self, relative_path: str) -> bytes:
        path = self._target(relative_path)
        try:
            return read_regular_bytes_nofollow(path, max_bytes=_max_bytes(relative_path))
        except OSError as exc:
            code = {errno.ENOENT: _Code.MISSING, errno.EFBIG: _Code.TOO_LARGE}.get(
                exc.errno or 0, _Code.INTEGRITY_MISMATCH,
            )
            raise CommissioningEvidenceStoreError(code, f"could not read {relative_path}: {exc}") from exc

    def _identity(self, relative_path: str, raw: bytes) -> ArtifactIdentity:
        return ArtifactIdentity(
            bundle_kind=BUNDLE_KIND,
            bundle_id=self.session_id,
            relative_path=relative_path,
            sha256=hashlib.sha256(raw).hexdigest(),
            byte_size=len(raw),
        )

    def identify_artifact(self, relative_path: str) -> ArtifactIdentity:
        """The identity of a file already in the bundle, from a bounded read of its exact bytes."""

        return self._identity(relative_path, self._read(relative_path))

    def reopen_artifact(self, artifact: ArtifactIdentity) -> bytes:
        if artifact.byte_size > _max_bytes(artifact.relative_path):
            raise CommissioningEvidenceStoreError(_Code.TOO_LARGE, "evidence artifact exceeds its size limit")
        raw = self._read(artifact.relative_path)
        if self._identity(artifact.relative_path, raw) != artifact:
            raise CommissioningEvidenceStoreError(
                _Code.INTEGRITY_MISMATCH, "evidence artifact bytes do not match their exact identity",
            )
        return raw

    def reopen_json_artifact(self, artifact: ArtifactIdentity) -> dict[str, Any]:
        try:
            value = json.loads(self.reopen_artifact(artifact))
        except ValueError as exc:
            raise CommissioningEvidenceStoreError(_Code.MALFORMED, f"evidence artifact is invalid JSON: {exc}") from exc
        if not isinstance(value, dict):
            raise CommissioningEvidenceStoreError(_Code.MALFORMED, "evidence JSON artifact must be an object")
        return value

    def publish_json_artifact(self, relative_path: str, payload: Mapping[str, Any]) -> ArtifactIdentity:
        """Publish canonical JSON once: the same bytes again are not a conflict, different bytes are."""

        try:
            raw = canonical_json_bytes(dict(payload))
        except (TypeError, ValueError) as exc:
            raise CommissioningEvidenceStoreError(
                _Code.MALFORMED, f"JSON evidence is not finite canonical data: {exc}",
            ) from exc
        relative_path = _artifact_path(relative_path)
        if len(raw) > _max_bytes(relative_path):
            raise CommissioningEvidenceStoreError(_Code.TOO_LARGE, "evidence artifact exceeds its size limit")
        target = self._target(relative_path)
        if target.exists() or target.is_symlink():
            if self._read(relative_path) != raw:
                raise CommissioningEvidenceStoreError(
                    _Code.PATH_CONFLICT, "write-once evidence path already contains different bytes",
                )
            return self._identity(relative_path, raw)
        try:
            if shutil.disk_usage(self.bundle_dir).free - len(raw) < MIN_FREE_SPACE_AFTER_PUBLISH_BYTES:
                raise CommissioningEvidenceStoreError(
                    _Code.INSUFFICIENT_SPACE, "insufficient free space for a durable evidence publish",
                )
            self._make_parents(target)
            atomic_write_bytes(target, raw, mode=BUNDLE_FILE_MODE, durable=True)
        except OSError as exc:
            raise CommissioningEvidenceStoreError(_Code.PERSIST_FAILED, f"could not save evidence: {exc}") from exc
        return self._identity(relative_path, raw)

    def write_live(self, relative_path: str, document: Mapping[str, Any]) -> int:
        """Atomically replace run status and return its size in bytes; raw evidence stays write-once (ADR-0017)."""
        target = self._target(_artifact_path(relative_path))
        try:
            self._make_parents(target)
            atomic_write_json(target, document, mode=BUNDLE_FILE_MODE)
            return target.stat().st_size
        except OSError as exc:
            raise CommissioningEvidenceStoreError(_Code.PERSIST_FAILED, str(exc)) from exc


def create_evidence_store(topology: OutputTopology) -> CommissioningEvidenceStore:
    """The store of a new bundle, which marks an open one abandoned and prunes finished ones."""
    info = open_bundle(topology)
    if info is None:
        raise CrossoverV2Refused("could not open a commissioning evidence bundle for this session")
    return CommissioningEvidenceStore.open(info["bundle_dir"], expected_session_id=info["session_id"])
