# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Active-speaker commissioning bundle: one durable, hashed, retention-bounded directory per commissioning attempt.
Manifest primitives come from ``jasper.audio_measurement.bundles``.

- **Split authority.** ``info.json`` is never reconstructed into measurement or candidate authority. A FRESH bundle
  directory also owns the exact admission marker; a missing one refuses audible production work.
- **Fail-soft forensic writes.** A write that fails logs one ``active_speaker.bundle_write_failed`` WARNING and
  returns ``None``. The flow may continue as non-admitted diagnostic evidence, but no production playback or positive
  authority may be minted from it.
"""

from __future__ import annotations

import functools
import logging
import os
import shutil
import time
import uuid
from pathlib import Path
from typing import Any, Mapping

from jasper.audio_measurement.bundles import (
    BundleError,
    _read_json,
    record_artifact,
    write_json_artifact,
)
from jasper.audio_measurement.admission.excitation_artifacts import (
    ensure_directory_mode,
    AdmissionArtifactError,
    AdmissionAuthority,
    create_admission_authority,
    open_admission_authority,
)
from jasper.platform.json_fields import sha256_file
from jasper.platform.log_event import log_event
from jasper.output.topology import OutputTopology, canonical_fingerprint
from jasper.platform.paths import resolve_state_path

from . import measurement as _measurement
from .capture_geometry import DRIVER_PLACEMENT_POLICY_ID
from jasper.identity.install_profile import BUILD_MANIFEST_FILE

logger = logging.getLogger(__name__)

BUNDLE_SCHEMA_VERSION = 1
BUNDLE_KIND = "jts_active_speaker_commissioning_bundle"

DEFAULT_SESSIONS_DIR = Path("/var/lib/jasper/active_speaker/sessions")
SESSIONS_DIR_ENV = "JASPER_ACTIVE_SPEAKER_SESSIONS_DIR"

# Sized for twelve sessions of one ~1-2 MiB capture WAV per prompted position, around 30 MB each. A RETENTION budget
# only; the publish-time free-space precondition is
# ``commissioning_evidence_store.MIN_FREE_SPACE_AFTER_PUBLISH_BYTES``.
DEFAULT_SESSIONS_MAX_BYTES = 1024 * 1024 * 1024
SESSIONS_MAX_BYTES_ENV = "JASPER_ACTIVE_SPEAKER_SESSIONS_MAX_BYTES"
DEFAULT_SESSIONS_MAX_BUNDLES = 12
SESSIONS_MAX_BUNDLES_ENV = "JASPER_ACTIVE_SPEAKER_SESSIONS_MAX_BUNDLES"

BUNDLE_FILE_MODE = 0o640

# ``closed`` ends a measurement session without claiming success or adoption.
_VALID_STATES = frozenset({"open", "closed", "proposal_ready", "applied", "failed", "abandoned"})
_UNFINISHED_STATES = frozenset({"open", "proposal_ready"})

_BUILD_MANIFEST_PATH = BUILD_MANIFEST_FILE


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if not raw or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError:
        return default
    return value if value > 0 else default


def _default_sessions_dir() -> Path:
    return resolve_state_path(None, SESSIONS_DIR_ENV, DEFAULT_SESSIONS_DIR)


def sessions_dir() -> Path:
    return _default_sessions_dir()


def _sessions_max_bytes() -> int:
    return _env_int(SESSIONS_MAX_BYTES_ENV, DEFAULT_SESSIONS_MAX_BYTES)


def _sessions_max_bundles() -> int:
    return _env_int(SESSIONS_MAX_BUNDLES_ENV, DEFAULT_SESSIONS_MAX_BUNDLES)


def _fail_soft(op: str):
    """Wrap a public write entry point in the module's fail-soft contract. The log line's session id is the basename
    of the ``bundle_dir`` argument, the first parameter of every wrapped function except :func:`open_bundle`, which
    has no bundle yet when it can fail.
    """

    def decorator(fn):
        @functools.wraps(fn)
        def wrapper(*args, **kwargs):
            try:
                return fn(*args, **kwargs)
            except (OSError, BundleError, AdmissionArtifactError, ValueError) as exc:
                bundle_dir = kwargs.get("bundle_dir")
                if bundle_dir is None and args and isinstance(args[0], Path):
                    bundle_dir = args[0]
                session_id = bundle_dir.name if isinstance(bundle_dir, Path) else None
                log_event(
                    logger,
                    "active_speaker.bundle_write_failed",
                    level=logging.WARNING,
                    session=session_id,
                    op=op,
                    error=str(exc),
                )
                return None

        return wrapper

    return decorator


def _safe_slug(value: Any, *, fallback: str) -> str:
    text = str(value or "").strip().lower()
    out = "".join(ch if ch.isalnum() or ch in {"-", "_"} else "_" for ch in text)
    out = "_".join(part for part in out.split("_") if part)
    return out[:64] or fallback


def capture_artifact_relpath(kind: str, group: Any) -> str:
    """The bundle-relative WAV path of one capture, minted BEFORE the write, so the WAV on disk and the path
    :func:`register_capture` enters are one.
    """

    slug = _safe_slug(group, fallback="group")
    return f"summed/{kind}_{slug}_{uuid.uuid4().hex}.wav"


def _detect_build_sha() -> str | None:
    """``JASPER_GIT_SHA`` from the install-time build manifest. An absent, unknown or dev value is ``None``: a
    forensic field, not a cache-busting token that needs SOME value.
    """

    try:
        with _BUILD_MANIFEST_PATH.open() as f:
            for raw_line in f:
                line = raw_line.strip()
                if not line.startswith("JASPER_GIT_SHA="):
                    continue
                sha = line.split("=", 1)[1].strip()
                return sha if sha and sha not in {"unknown", "dev"} else None
    except OSError:
        return None
    return None


def _calibration_sha256(calibration_id: str) -> str | None:
    """Any lookup failure yields ``None``: a forensic field, never a gate."""

    if not calibration_id:
        return None
    try:
        from jasper.audio_measurement.calibration import load_calibration_record  # lazy: keeps NumPy out of jasper-web

        record = load_calibration_record(calibration_id)
    except (FileNotFoundError, ValueError, OSError, KeyError, TypeError):
        return None
    sha = getattr(record, "file_sha256", None)
    if sha:
        return str(sha)
    try:
        return sha256_file(Path(record.raw_path))
    except OSError:
        return None


def _info_path(bundle_dir: Path) -> Path:
    return bundle_dir / "info.json"


def _read_info(bundle_dir: Path) -> dict[str, Any]:
    return _read_json(_info_path(bundle_dir))


def _write_info(bundle_dir: Path, info: Mapping[str, Any]) -> dict[str, Any]:
    payload = dict(info)
    write_json_artifact(
        bundle_dir,
        "info.json",
        payload,
        kind="jts_active_speaker_bundle_info",
        schema_version=BUNDLE_SCHEMA_VERSION,
        file_mode=BUNDLE_FILE_MODE,
    )
    return payload


def _bundle_byte_size(bundle_dir: Path) -> int:
    total = 0
    for path in bundle_dir.rglob("*"):
        if path.is_file():
            try:
                total += path.stat().st_size
            except OSError:
                continue
    return total


def started_at_s(info: Mapping[str, Any]) -> float:
    try:
        return float(info.get("started_at") or 0)
    except (TypeError, ValueError):
        return 0.0


def _iter_bundle_dirs(root: Path) -> list[Path]:
    """Parseable bundle directories, newest ``started_at`` first."""

    if not root.is_dir():
        return []
    candidates: list[tuple[float, str, Path]] = []
    for sub in root.iterdir():
        if not sub.is_dir() or not _info_path(sub).exists():
            continue
        try:
            info = _read_info(sub)
        except BundleError:
            continue
        candidates.append((started_at_s(info), sub.name, sub))
    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return [bundle_dir for _, _, bundle_dir in candidates]


def _iter_retention_dirs(root: Path) -> list[Path]:
    """All bundle-shaped directories, interrupted partial creates included."""

    if not root.is_dir():
        return []
    candidates: list[tuple[float, str, Path]] = []
    for sub in root.iterdir():
        if not sub.is_dir():
            continue
        started_at: float | None = None
        if _info_path(sub).exists():
            try:
                info = _read_info(sub)
                started_at = float(info.get("started_at") or 0.0)
            except (BundleError, TypeError, ValueError):
                started_at = None
        if started_at is None:
            try:
                started_at = sub.stat().st_mtime
            except OSError:
                started_at = 0.0
        candidates.append((started_at, sub.name, sub))
    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    return [bundle_dir for _, _, bundle_dir in candidates]


def _abandon_open_bundles(root: Path) -> None:
    for bundle_dir in _iter_bundle_dirs(root):
        try:
            info = _read_info(bundle_dir)
        except BundleError:
            continue
        if info.get("state") == "open":
            _write_info(
                bundle_dir,
                {
                    **info,
                    "state": "abandoned",
                    "updated_at": time.time(),
                },
            )


@_fail_soft("open_bundle")
def open_bundle(
    topology: OutputTopology,
    *,
    calibration_id: str,
    comparison_set_fingerprint: str | None = None,
    mic_calibration_sha256: str | None = None,
    build_sha: str | None = None,
    now: float | None = None,
    sessions_dir: Path | None = None,
) -> dict[str, Any] | None:
    """Open a new commissioning bundle, first marking any ``open`` one ``abandoned``: at most one is open at a time.
    ``None`` on an I/O failure; evidence taken after that has no exact authority, so it cannot enter the admitted
    playback/candidate path.
    """

    root = sessions_dir if sessions_dir is not None else _default_sessions_dir()
    root.mkdir(parents=True, exist_ok=True)
    _abandon_open_bundles(root)

    session_id = uuid.uuid4().hex[:12]
    bundle_dir = root / session_id
    created_at = now if now is not None else time.time()
    resolved_build_sha = build_sha if build_sha is not None else _detect_build_sha()
    resolved_mic_sha = (
        mic_calibration_sha256
        if mic_calibration_sha256 is not None
        else _calibration_sha256(calibration_id)
    )

    # A topology of an unexpected shape degrades to "no bundle recorded" rather than crashing the flow it describes.
    try:
        topology_fingerprints = {
            "topology_id": topology.topology_id,
            "topology_fingerprint": canonical_fingerprint(
                {
                    "topology_id": topology.topology_id,
                    "hardware": topology.hardware.to_dict(),
                }
            ),
            "output_assignments": [
                {
                    "group_id": target["speaker_group_id"],
                    "role": target["role"],
                    "physical_output_index": target["output_index"],
                }
                for target in _measurement.active_driver_targets(topology)
            ],
        }
    except (AttributeError, TypeError, KeyError) as exc:
        raise BundleError(f"malformed output topology: {exc}") from exc

    # Only after every pure input has validated, so a malformed caller cannot leave a marker-only directory behind.
    create_admission_authority(
        bundle_dir,
        bundle_kind=BUNDLE_KIND,
        bundle_id=session_id,
    )

    info = {
        "bundle_schema_version": BUNDLE_SCHEMA_VERSION,
        "kind": BUNDLE_KIND,
        "session_id": session_id,
        "started_at": created_at,
        "updated_at": created_at,
        "state": "open",
        "fingerprints": {
            **topology_fingerprints,
            "mic": {
                "calibration_id": str(calibration_id or ""),
                "calibration_sha256": resolved_mic_sha,
            },
            "comparison_set_fingerprint": comparison_set_fingerprint,
            "build_sha": resolved_build_sha,
        },
        "placement": {"policy_id": DRIVER_PLACEMENT_POLICY_ID},
    }
    ensure_directory_mode(bundle_dir)
    _write_info(bundle_dir, info)
    result = {**info, "bundle_dir": str(bundle_dir)}
    enforce_retention(root)
    return result


def open_bundle_admission_authority(
    bundle_dir: str | Path,
    *,
    expected_session_id: str,
) -> AdmissionAuthority:
    """Open only a bundle with its exact admission marker. A bundle without one stays historical evidence: nothing
    here creates or repairs a marker on an existing directory.
    """

    target = Path(bundle_dir)
    info = _read_info(target)
    if info.get("kind") != BUNDLE_KIND or info.get("session_id") != expected_session_id:
        raise BundleError("commissioning bundle identity does not match its session")
    return open_admission_authority(
        target,
        expected_bundle_kind=BUNDLE_KIND,
        expected_bundle_id=expected_session_id,
    )


@_fail_soft("mark_state")
def mark_state(bundle_dir: Path, state: str) -> dict[str, Any] | None:
    if state not in _VALID_STATES:
        raise BundleError(f"unsupported bundle state: {state!r}")
    info = _read_info(bundle_dir)
    return _write_info(
        bundle_dir,
        {
            **info,
            "state": state,
            "updated_at": time.time(),
        },
    )


@_fail_soft("register_capture")
def register_capture(bundle_dir: Path, *, relative_path: str) -> dict[str, Any] | None:
    """Enter a capture WAV the caller already wrote at ``relative_path`` (:func:`capture_artifact_relpath`) in the
    artifact manifest.
    """

    return record_artifact(bundle_dir, relative_path, kind="jts_active_speaker_capture_wav")


def summarize_bundle(bundle_dir: Path) -> dict[str, Any]:
    """``info.json`` plus its ``bundle_dir``; a missing or malformed bundle raises."""

    if not bundle_dir.is_dir():
        raise BundleError(f"{bundle_dir} is not a directory")
    info = dict(_read_info(bundle_dir))
    info["bundle_dir"] = str(bundle_dir)
    return info


def list_bundles(root: Path, *, limit: int = 20) -> list[dict[str, Any]]:
    """Newest first, partial and malformed bundles skipped."""

    if limit <= 0:
        return []
    entries: list[dict[str, Any]] = []
    for bundle_dir in _iter_bundle_dirs(root)[:limit]:
        try:
            entries.append(summarize_bundle(bundle_dir))
        except BundleError:
            continue
    return entries


def enforce_retention(
    root: Path,
    *,
    max_bytes: int | None = None,
    max_bundles: int | None = None,
) -> None:
    """Delete the oldest whole bundles once storage exceeds a cap.

    Every unfinished COMPLETE bundle and the newest complete one are protected, so a live or just-completed session
    cannot be evicted by its own size. An interrupted directory without a parseable ``info.json`` counts against both
    caps and is never protected. Any I/O error WARNs and stops the sweep.
    """

    try:
        _enforce_retention(
            root,
            max_bytes=max_bytes if max_bytes is not None else _sessions_max_bytes(),
            max_bundles=(
                max_bundles if max_bundles is not None else _sessions_max_bundles()
            ),
        )
    except (OSError, BundleError) as exc:
        log_event(
            logger,
            "active_speaker.bundle_write_failed",
            level=logging.WARNING,
            session=None,
            op="enforce_retention",
            error=str(exc),
        )


def _enforce_retention(root: Path, *, max_bytes: int, max_bundles: int) -> None:
    bundle_dirs = _iter_retention_dirs(root)  # newest-first, including partials
    if not bundle_dirs:
        return

    complete_dirs = _iter_bundle_dirs(root)
    protected: set[Path] = {complete_dirs[0]} if complete_dirs else set()
    for bundle_dir in complete_dirs:
        try:
            info = _read_info(bundle_dir)
        except BundleError:
            continue
        if info.get("state") in _UNFINISHED_STATES:
            protected.add(bundle_dir)

    sizes = {bundle_dir: _bundle_byte_size(bundle_dir) for bundle_dir in bundle_dirs}
    kept_count = len(protected)
    kept_bytes = sum(sizes.get(bundle_dir, 0) for bundle_dir in protected)

    for bundle_dir in bundle_dirs:
        if bundle_dir in protected:
            continue
        size = sizes.get(bundle_dir, 0)
        if kept_count < max_bundles and kept_bytes + size <= max_bytes:
            kept_count += 1
            kept_bytes += size
            continue
        shutil.rmtree(bundle_dir, ignore_errors=True)
