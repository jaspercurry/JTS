# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The strict identity of a measurement artifact, and the fingerprint of an exact
JSON object. Feature bundles keep their paths, manifests, envelopes and verdicts."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any, Mapping

from jasper.audio_measurement.fingerprinted_record import FingerprintedRecord
from jasper.platform import json_fields
from jasper.platform.json_fields import freeze_json, require_sha256_hex


class EvidenceIdentityError(ValueError):
    """Serialized evidence is malformed, ambiguous, or self-inconsistent."""


def _text(value: Any, *, field_name: str) -> str:
    if not isinstance(value, str) or not value or value != value.strip():
        raise EvidenceIdentityError(f"{field_name} must be a non-empty trimmed string")
    return value


def json_fingerprint(value: Mapping[str, Any], *, field_name: str = "payload") -> str:
    if not isinstance(value, Mapping) or not value:
        raise EvidenceIdentityError(f"{field_name} must be a non-empty mapping")
    return json_fields.json_fingerprint(
        freeze_json(value, field=field_name, error=EvidenceIdentityError)
    )


def _fingerprint(payload: Mapping[str, Any]) -> str:
    return json_fingerprint(payload, field_name="identity payload")


def require_bundle_relative_path(value: Any) -> str:
    """``value`` when it is a normalized POSIX path that stays inside its bundle."""
    relative_path = _text(value, field_name="relative_path")
    path = PurePosixPath(relative_path)
    if (
        path.is_absolute()
        or relative_path != path.as_posix()
        or relative_path in {".", ".."}
        or any(part in {"", ".", ".."} for part in path.parts)
        or "\\" in relative_path
    ):
        raise EvidenceIdentityError(
            "relative_path must be a normalized bundle-relative POSIX path"
        )
    return relative_path


@dataclass(frozen=True)
class ArtifactIdentity(FingerprintedRecord):
    """Content-addressed identity for one feature-owned bundle artifact."""

    bundle_kind: str
    bundle_id: str
    relative_path: str
    sha256: str
    byte_size: int
    fingerprint: str = field(init=False)

    def __post_init__(self) -> None:
        bundle_kind = _text(self.bundle_kind, field_name="bundle_kind")
        bundle_id = _text(self.bundle_id, field_name="bundle_id")
        relative_path = require_bundle_relative_path(self.relative_path)
        digest = require_sha256_hex(self.sha256, field="sha256", error=EvidenceIdentityError)
        if type(self.byte_size) is not int or self.byte_size < 0:
            raise EvidenceIdentityError("byte_size must be a non-negative integer")
        object.__setattr__(self, "bundle_kind", bundle_kind)
        object.__setattr__(self, "bundle_id", bundle_id)
        object.__setattr__(self, "relative_path", relative_path)
        object.__setattr__(self, "sha256", digest)
        object.__setattr__(self, "fingerprint", _fingerprint(self._core()))

    def _core(self) -> dict[str, Any]:
        return {
            "schema_version": 1,
            "kind": "jts_measurement_artifact_identity",
            "bundle_kind": self.bundle_kind,
            "bundle_id": self.bundle_id,
            "relative_path": self.relative_path,
            "sha256": self.sha256,
            "byte_size": self.byte_size,
        }
