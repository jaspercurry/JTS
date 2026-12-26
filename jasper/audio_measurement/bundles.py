# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Neutral artifact-manifest primitives for acoustic evidence bundles.

Feature packages own their bundle schema, directory, retention, validation,
and authority rules. A bundle is forensic evidence: reading it never grants
playback or apply authority.

An artifact ``kind`` carries its owner, ``jts_<owner>_<name>``, when WRITTEN
(:func:`validate_artifact_kind`). When READ, an unknown kind is data, not an
error: count it, show it, pass it through.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from jasper.platform.atomic_io import atomic_write_json
from jasper.platform.json_fields import sha256_file
from jasper.platform.log_event import log_event

CURRENT_ARTIFACT_MANIFEST_VERSION = 1
ARTIFACT_MANIFEST_NAME = "artifact_manifest.json"
BUNDLE_SCHEMA_VERSION = 1
BUNDLE_FILE_MODE = 0o640

KIND_NAMESPACE_PREFIX = "jts_"

logger = logging.getLogger(__name__)


class BundleError(RuntimeError):
    """An evidence bundle or artifact manifest is missing or malformed."""


def is_namespaced_kind(kind: str) -> bool:
    """Three underscore-separated parts is the floor, so ``jts_room``, a prefix
    with no artifact name, does not pass."""

    if not kind.startswith(KIND_NAMESPACE_PREFIX):
        return False
    parts = kind.split("_")
    return len(parts) >= 3 and all(parts)


def validate_artifact_kind(kind: str) -> str:
    """Every kind in the tree is a source literal, so a violation is a programming
    error that surfaces the first time the writing path is exercised."""

    if not isinstance(kind, str) or not kind:
        raise BundleError("artifact kind must be a non-empty string")
    if is_namespaced_kind(kind):
        return kind
    raise BundleError(
        f"artifact kind {kind!r} is not namespaced: a kind is written as "
        f"'{KIND_NAMESPACE_PREFIX}<owner>_<name>' so the manifest says which "
        "feature owns it."
    )


@dataclass(frozen=True)
class ArtifactEntry:
    path: str
    kind: str
    sha256: str
    byte_size: int
    dependencies: tuple[str, ...] = ()
    schema_version: int | None = None

    def to_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {
            "path": self.path,
            "kind": self.kind,
            "sha256": self.sha256,
            "byte_size": self.byte_size,
            "dependencies": list(self.dependencies),
        }
        if self.schema_version is not None:
            out["schema_version"] = self.schema_version
        return out


def _read_json(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text())
    except OSError as exc:
        raise BundleError(f"could not read {path.name}: {exc}") from exc
    except ValueError as exc:
        raise BundleError(f"{path.name} is invalid JSON: {exc}") from exc
    if not isinstance(data, dict):
        raise BundleError(f"{path.name} must be a JSON object")
    return data


def relative_artifact_path(bundle_dir: Path, artifact_path: Path | str) -> str:
    """The canonical bundle-relative path; refuses traversal and the manifest itself."""

    bundle_root = bundle_dir.resolve()
    path = Path(artifact_path)
    if not path.is_absolute():
        path = bundle_dir / path
    try:
        rel = path.resolve().relative_to(bundle_root)
    except ValueError as exc:
        raise BundleError(
            f"artifact path {artifact_path!s} is outside bundle"
        ) from exc
    if rel.name == ARTIFACT_MANIFEST_NAME:
        raise BundleError("artifact_manifest.json cannot list itself")
    if any(part in {"", ".", ".."} for part in rel.parts):
        raise BundleError(f"artifact path {artifact_path!s} is not normalized")
    return rel.as_posix()


def _safe_manifest_dependencies(
    bundle_dir: Path,
    dependencies: Iterable[str],
) -> tuple[str, ...]:
    out: list[str] = []
    for dependency in dependencies:
        try:
            out.append(relative_artifact_path(bundle_dir, dependency))
        except BundleError:
            log_event(
                logger,
                "audio_measurement.bundle_dependency_ignored",
                path=dependency,
                level=logging.WARNING,
            )
    return tuple(sorted(set(out)))


def _manifest_path(bundle_dir: Path) -> Path:
    return bundle_dir / ARTIFACT_MANIFEST_NAME


def _read_manifest_artifacts(bundle_dir: Path) -> list[dict[str, Any]]:
    manifest_path = _manifest_path(bundle_dir)
    if not manifest_path.exists():
        return []
    data = _read_json(manifest_path)
    artifacts = data.get("artifacts")
    if not isinstance(artifacts, list):
        raise BundleError("artifact_manifest.json artifacts must be a list")
    return [artifact for artifact in artifacts if isinstance(artifact, dict)]


def read_artifact_manifest(bundle_dir: Path) -> dict[str, Any]:
    return _read_json(_manifest_path(bundle_dir))


def _bundle_schema_version(bundle_dir: Path, info: dict[str, Any] | None = None) -> int:
    """``info`` when it is the ``info.json`` payload about to be written."""

    if info is None:
        info = _read_json(bundle_dir / "info.json")
    owner_schema = info.get("bundle_schema_version")
    if type(owner_schema) is not int or owner_schema <= 0:
        raise BundleError("info.json bundle_schema_version must be a positive integer")
    return owner_schema


def record_artifact(
    bundle_dir: Path,
    artifact_path: Path | str,
    *,
    kind: str,
    dependencies: Iterable[str] = (),
    schema_version: int | None = None,
) -> dict[str, Any]:
    """Record one artifact in the owning feature's manifest, upserted by
    normalized relative path. Per-file writes are atomic, but callers must still
    serialize writes to one bundle.
    """

    validate_artifact_kind(kind)
    bundle_dir.mkdir(parents=True, exist_ok=True)
    rel_path = relative_artifact_path(bundle_dir, artifact_path)
    path = bundle_dir / rel_path
    try:
        stat = path.stat()
    except OSError as exc:
        raise BundleError(f"artifact {rel_path} cannot be stat'ed: {exc}") from exc
    bundle_schema_version = _bundle_schema_version(bundle_dir)

    try:
        artifacts = _read_manifest_artifacts(bundle_dir)
    except BundleError as exc:
        log_event(
            logger,
            "audio_measurement.bundle_manifest_reset",
            bundle=bundle_dir,
            error=exc,
            level=logging.WARNING,
        )
        artifacts = []

    entry = ArtifactEntry(
        path=rel_path,
        kind=kind,
        sha256=sha256_file(path),
        byte_size=stat.st_size,
        dependencies=_safe_manifest_dependencies(bundle_dir, dependencies),
        schema_version=schema_version,
    ).to_dict()
    by_path: dict[str, dict[str, Any]] = {}
    for artifact in artifacts:
        raw_path = artifact.get("path")
        if not isinstance(raw_path, str):
            continue
        try:
            existing_rel_path = relative_artifact_path(bundle_dir, raw_path)
        except BundleError:
            log_event(
                logger,
                "audio_measurement.bundle_manifest_entry_dropped",
                path=raw_path,
                level=logging.WARNING,
            )
            continue
        by_path[existing_rel_path] = {**artifact, "path": existing_rel_path}
    by_path[rel_path] = entry
    manifest = {
        "manifest_schema_version": CURRENT_ARTIFACT_MANIFEST_VERSION,
        "bundle_schema_version": bundle_schema_version,
        "generated_at": time.time(),
        "artifacts": [by_path[path] for path in sorted(by_path)],
    }
    atomic_write_json(
        _manifest_path(bundle_dir), manifest, mode=None,
        group_from_parent=False, default=str,
    )
    return entry


def write_json_artifact(
    bundle_dir: Path,
    relative_path: str,
    payload: dict[str, Any],
    *,
    kind: str,
    dependencies: Iterable[str] = (),
    schema_version: int | None = None,
    file_mode: int | None = None,
) -> None:
    """``kind`` and the bundle schema are validated before the payload is written,
    so a refused write leaves no unrecorded file behind."""

    validate_artifact_kind(kind)
    rel_path = relative_artifact_path(bundle_dir, relative_path)
    _bundle_schema_version(bundle_dir, payload if rel_path == "info.json" else None)
    target_path = bundle_dir / rel_path
    target_path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(
        target_path, payload, mode=file_mode, group_from_parent=False, default=str,
    )
    record_artifact(
        bundle_dir,
        rel_path,
        kind=kind,
        dependencies=dependencies,
        schema_version=schema_version,
    )
