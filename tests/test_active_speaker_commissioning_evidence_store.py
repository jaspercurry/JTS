# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import errno
import hashlib
import json
import os
import stat
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace

import pytest

from jasper.active_speaker import commissioning_evidence_store
from jasper.active_speaker.bundles import (
    BUNDLE_KIND,
    DEFAULT_SESSIONS_MAX_BYTES,
    open_bundle,
)
from jasper.active_speaker.commissioning_evidence_store import (
    MAX_EVIDENCE_ARTIFACT_BYTES,
    MAX_NON_ARTIFACT_READ_BYTES,
    MIN_FREE_SPACE_AFTER_PUBLISH_BYTES,
    CommissioningEvidenceStore,
    CommissioningEvidenceStoreError,
    CommissioningEvidenceStoreErrorCode,
)
from jasper.audio_measurement.evidence_identity import ArtifactIdentity
from tests.active_speaker_fixtures import mono_output_topology


def _open_store(tmp_path: Path) -> CommissioningEvidenceStore:
    info = open_bundle(
        mono_output_topology(mode="active_3_way"),
        calibration_id="calibration-test",
        sessions_dir=tmp_path / "sessions",
    )
    assert info is not None
    return CommissioningEvidenceStore.open(
        info["bundle_dir"],
        expected_session_id=info["session_id"],
    )


def _doc(value: str) -> tuple[dict[str, str], bytes]:
    """One JSON document and the exact bytes that the store writes for it."""
    return {"v": value}, b'{"v":"%s"}' % value.encode()


def test_publish_is_write_once_idempotent_and_conflict_strict(
    tmp_path: Path,
) -> None:
    store = _open_store(tmp_path)
    first = store.publish_json_artifact("captures/one.json", _doc("one")[0])
    second = store.publish_json_artifact("captures/one.json", _doc("one")[0])

    assert second == first
    assert store.reopen_artifact(first) == _doc("one")[1]
    with pytest.raises(CommissioningEvidenceStoreError) as raised:
        store.publish_json_artifact("captures/one.json", _doc("different")[0])
    assert raised.value.code is CommissioningEvidenceStoreErrorCode.PATH_CONFLICT


def test_a_saved_take_is_synced_to_disk(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    store = _open_store(tmp_path)
    store.publish_json_artifact("captures/one.json", _doc("one")[0])
    calls: list[str] = []
    real_replace = os.replace

    def recording_replace(source, target) -> None:
        calls.append("replace")
        real_replace(source, target)

    monkeypatch.setattr(os, "replace", recording_replace)
    monkeypatch.setattr(os, "fsync", lambda _fd: calls.append("fsync"))

    store.publish_json_artifact("captures/two.json", _doc("two")[0])

    assert calls == ["fsync", "replace", "fsync"]


@pytest.mark.parametrize("fail", [False, True])
def test_live_snapshot_replaces_atomically_or_keeps_the_previous_document(tmp_path, monkeypatch, fail):
    store = _open_store(tmp_path)
    relative = "crossover_v2/run/run_manifest.json"
    before, after = {"status": "partial"}, {"status": "complete"}
    store.write_live(relative, before)
    if fail:
        def unavailable(*args, **kwargs):
            raise OSError(errno.ENOSPC, "")
        monkeypatch.setattr(commissioning_evidence_store, "atomic_write_json", unavailable)
        with pytest.raises(CommissioningEvidenceStoreError) as raised:
            store.write_live(relative, after)
        assert raised.value.code is CommissioningEvidenceStoreErrorCode.PERSIST_FAILED
    else:
        store.write_live(relative, after)
    document = json.loads((store.bundle_dir / commissioning_evidence_store.EVIDENCE_ROOT / "artifacts" / relative).read_text())
    assert document == (before if fail else after)


def test_open_requires_the_exact_existing_session(tmp_path: Path) -> None:
    store = _open_store(tmp_path)
    with pytest.raises(CommissioningEvidenceStoreError) as raised:
        CommissioningEvidenceStore.open(
            store.bundle_dir,
            expected_session_id="different-session",
        )
    assert raised.value.code is CommissioningEvidenceStoreErrorCode.WRONG_AUTHORITY


def test_paths_reject_traversal_parent_symlinks_and_file_symlinks(
    tmp_path: Path,
) -> None:
    store = _open_store(tmp_path)
    for unsafe in ("../escape", "/absolute", "nested/../escape", "bad\\path"):
        with pytest.raises(CommissioningEvidenceStoreError) as raised:
            store.publish_json_artifact(unsafe, _doc("blocked")[0])
        assert raised.value.code is CommissioningEvidenceStoreErrorCode.INVALID_PATH
        with pytest.raises(CommissioningEvidenceStoreError) as raised:
            store.write_live(unsafe, {})
        assert raised.value.code is CommissioningEvidenceStoreErrorCode.INVALID_PATH

    store.publish_json_artifact("seed.json", _doc("seed")[0])
    artifact_root = store.bundle_dir / "evidence/v1/artifacts"
    outside = tmp_path / "outside"
    outside.mkdir()
    (artifact_root / "escape").symlink_to(outside, target_is_directory=True)
    with pytest.raises(CommissioningEvidenceStoreError) as raised:
        store.publish_json_artifact("escape/new.json", _doc("blocked")[0])
    assert raised.value.code is CommissioningEvidenceStoreErrorCode.INVALID_PATH
    with pytest.raises(CommissioningEvidenceStoreError) as raised:
        store.write_live("escape/status.json", {})
    assert raised.value.code is CommissioningEvidenceStoreErrorCode.INVALID_PATH

    target = tmp_path / "target.json"
    target.write_bytes(b"target")
    link = artifact_root / "link.json"
    link.symlink_to(target)
    with pytest.raises(CommissioningEvidenceStoreError) as raised:
        store.identify_artifact("evidence/v1/artifacts/link.json")
    assert raised.value.code is CommissioningEvidenceStoreErrorCode.INTEGRITY_MISMATCH


def test_reads_are_bounded_and_detect_tamper_truncation_and_missing(
    tmp_path: Path,
) -> None:
    store = _open_store(tmp_path)
    artifact = store.publish_json_artifact("capture.json", _doc("original")[0])
    path = store.bundle_dir / artifact.relative_path

    with pytest.raises(CommissioningEvidenceStoreError) as raised:
        store.reopen_artifact(replace(artifact, bundle_id="another-session"))
    assert raised.value.code is CommissioningEvidenceStoreErrorCode.INTEGRITY_MISMATCH

    path.write_bytes(b"tampered")
    with pytest.raises(CommissioningEvidenceStoreError) as raised:
        store.reopen_artifact(artifact)
    assert raised.value.code is CommissioningEvidenceStoreErrorCode.INTEGRITY_MISMATCH

    path.write_bytes(b"cut")
    with pytest.raises(CommissioningEvidenceStoreError) as raised:
        store.reopen_artifact(artifact)
    assert raised.value.code is CommissioningEvidenceStoreErrorCode.INTEGRITY_MISMATCH

    path.write_bytes(b"a" * (MAX_EVIDENCE_ARTIFACT_BYTES + 1))
    with pytest.raises(CommissioningEvidenceStoreError) as raised:
        store.reopen_artifact(artifact)
    assert raised.value.code is CommissioningEvidenceStoreErrorCode.TOO_LARGE

    path.unlink()
    with pytest.raises(CommissioningEvidenceStoreError) as raised:
        store.reopen_artifact(artifact)
    assert raised.value.code is CommissioningEvidenceStoreErrorCode.MISSING

    oversized = ArtifactIdentity(
        bundle_kind=artifact.bundle_kind,
        bundle_id=artifact.bundle_id,
        relative_path="evidence/v1/artifacts/too-large.wav",
        sha256="0" * 64,
        byte_size=MAX_EVIDENCE_ARTIFACT_BYTES + 1,
    )
    with pytest.raises(CommissioningEvidenceStoreError) as raised:
        store.reopen_artifact(oversized)
    assert raised.value.code is CommissioningEvidenceStoreErrorCode.TOO_LARGE


def test_non_artifact_reads_are_bounded_at_the_wider_ceiling(
    tmp_path: Path,
) -> None:
    """A read outside ``evidence/v1/artifacts/`` is capped at 32 MiB, not 5 MiB."""
    store = _open_store(tmp_path)
    relative_path = "summed/take.wav"
    payload = b"a" * (MAX_EVIDENCE_ARTIFACT_BYTES + 1)
    target = store.bundle_dir / relative_path
    target.parent.mkdir(parents=True)
    target.write_bytes(payload)
    identity = ArtifactIdentity(
        bundle_kind=BUNDLE_KIND,
        bundle_id=store.session_id,
        relative_path=relative_path,
        sha256=hashlib.sha256(payload).hexdigest(),
        byte_size=len(payload),
    )
    assert store.reopen_artifact(identity) == payload

    oversized = ArtifactIdentity(
        bundle_kind=BUNDLE_KIND,
        bundle_id=store.session_id,
        relative_path=relative_path,
        sha256="0" * 64,
        byte_size=MAX_NON_ARTIFACT_READ_BYTES + 1,
    )
    with pytest.raises(CommissioningEvidenceStoreError) as raised:
        store.reopen_artifact(oversized)
    assert raised.value.code is CommissioningEvidenceStoreErrorCode.TOO_LARGE


def test_json_publish_is_canonical_and_strictly_reopened(tmp_path: Path) -> None:
    store = _open_store(tmp_path)
    artifact = store.publish_json_artifact(
        "quality/capture.json",
        {"z": 1, "nested": {"ok": True}, "a": "value"},
    )

    assert store.reopen_json_artifact(artifact) == {
        "a": "value",
        "nested": {"ok": True},
        "z": 1,
    }
    assert (store.bundle_dir / artifact.relative_path).read_bytes() == (
        b'{"a":"value","nested":{"ok":true},"z":1}'
    )


@pytest.mark.parametrize("raw", [b"[1]", b"{", b"\xff"])
def test_a_file_that_is_not_a_json_object_is_malformed(tmp_path: Path, raw: bytes) -> None:
    store = _open_store(tmp_path)
    (store.bundle_dir / "other").write_bytes(raw)
    with pytest.raises(CommissioningEvidenceStoreError) as raised:
        store.reopen_json_artifact(store.identify_artifact("other"))
    assert raised.value.code is CommissioningEvidenceStoreErrorCode.MALFORMED


def test_disk_usage_failure_is_a_stable_store_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import jasper.active_speaker.commissioning_evidence_store as evidence_store

    store = _open_store(tmp_path)

    def fail_disk_usage(_path: Path) -> None:
        raise OSError("simulated disk usage failure")

    monkeypatch.setattr(evidence_store.shutil, "disk_usage", fail_disk_usage)
    with pytest.raises(CommissioningEvidenceStoreError) as raised:
        store.publish_json_artifact("disk-usage.json", _doc("value")[0])
    assert raised.value.code is CommissioningEvidenceStoreErrorCode.PERSIST_FAILED


def test_filesystem_metadata_failures_use_the_store_error_taxonomy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _open_store(tmp_path)
    real_chmod = os.chmod

    def fail_artifact_chmod(path: str | Path, mode: int) -> None:
        if Path(path).name == "artifacts":
            raise OSError("simulated chmod failure")
        real_chmod(path, mode)

    monkeypatch.setattr(os, "chmod", fail_artifact_chmod)
    with pytest.raises(CommissioningEvidenceStoreError) as raised:
        store.publish_json_artifact("metadata.json", _doc("value")[0])
    assert raised.value.code is CommissioningEvidenceStoreErrorCode.PERSIST_FAILED


def test_directory_creation_failure_uses_the_store_error_taxonomy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _open_store(tmp_path)
    real_mkdir = Path.mkdir

    def fail_artifact_mkdir(path: Path, *args, **kwargs) -> None:
        if path.name == "artifacts":
            raise OSError("simulated mkdir failure")
        real_mkdir(path, *args, **kwargs)

    monkeypatch.setattr(Path, "mkdir", fail_artifact_mkdir)
    with pytest.raises(CommissioningEvidenceStoreError) as raised:
        store.publish_json_artifact("mkdir.json", _doc("value")[0])
    assert raised.value.code is CommissioningEvidenceStoreErrorCode.PERSIST_FAILED


def test_publish_refuses_per_artifact_and_free_space_limits(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import jasper.active_speaker.commissioning_evidence_store as evidence_store

    store = _open_store(tmp_path)

    monkeypatch.setattr(evidence_store, "MAX_EVIDENCE_ARTIFACT_BYTES", 2)
    with pytest.raises(CommissioningEvidenceStoreError) as raised:
        store.publish_json_artifact("oversized.json", _doc("123")[0])
    assert raised.value.code is CommissioningEvidenceStoreErrorCode.TOO_LARGE

    monkeypatch.setattr(
        evidence_store,
        "MAX_EVIDENCE_ARTIFACT_BYTES",
        MAX_EVIDENCE_ARTIFACT_BYTES,
    )
    monkeypatch.setattr(
        evidence_store.shutil,
        "disk_usage",
        lambda _path: SimpleNamespace(free=MIN_FREE_SPACE_AFTER_PUBLISH_BYTES),
    )
    with pytest.raises(CommissioningEvidenceStoreError) as raised:
        store.publish_json_artifact("space.json", _doc("1")[0])
    assert raised.value.code is CommissioningEvidenceStoreErrorCode.INSUFFICIENT_SPACE


@pytest.mark.parametrize("umask", [0o022, 0o077])
def test_new_artifact_inherits_the_sessions_directory_group(
    tmp_path: Path, umask: int,
) -> None:
    """The measurement service runs with ``UMask=0077``."""
    shared_gid = next((gid for gid in os.getgroups() if gid != os.getegid()), os.getegid())
    sessions = tmp_path / "sessions"
    sessions.mkdir()
    os.chown(sessions, -1, shared_gid)
    # Mirror the installer-owned parent (deploy/lib/install/state-and-secrets.sh
    # `d:2770`): the setgid bit is what confers the group on Linux.
    sessions.chmod(stat.S_ISGID | 0o770)
    previous = os.umask(umask)
    try:
        store = _open_store(tmp_path)
        artifact = store.publish_json_artifact("nested/group-owned.json", _doc("owned")[0])
    finally:
        os.umask(previous)
    path = store.bundle_dir / artifact.relative_path
    assert store.reopen_artifact(artifact) == _doc("owned")[1]
    assert path.stat().st_gid == path.parent.stat().st_gid
    assert path.stat().st_mode & 0o7777 == 0o640
    # The mode the store requests carries no SGID (a hardened unit refuses one). Whether
    # mkdir already lands on it under the setgid `sessions` parent is a
    # kernel/filesystem detail this test does not pin -- only that the
    # permission bits end up correct and the group still inherits.
    assert store.bundle_dir.stat().st_mode & 0o777 == 0o750
    assert store.bundle_dir.stat().st_gid == shared_gid
    parent = path.parent
    while parent != sessions:
        assert parent.stat().st_mode & 0o777 == 0o750
        parent = parent.parent


def test_publish_headroom_is_frozen_and_not_derived_from_retention() -> None:
    """The publish-time free-space floor answers "how much room must a publish
    leave behind"; ``DEFAULT_SESSIONS_MAX_BYTES`` answers "how much history do
    we keep".
    """
    assert MIN_FREE_SPACE_AFTER_PUBLISH_BYTES == 256 * 1024 * 1024
    assert MIN_FREE_SPACE_AFTER_PUBLISH_BYTES != DEFAULT_SESSIONS_MAX_BYTES
    # Still comfortably above one crossover-v2 cloud session's own evidence
    # (15 accepted captures, each bounded by MAX_EVIDENCE_ARTIFACT_BYTES), which
    # is the run the raise was made for.
    assert MIN_FREE_SPACE_AFTER_PUBLISH_BYTES >= 15 * MAX_EVIDENCE_ARTIFACT_BYTES
