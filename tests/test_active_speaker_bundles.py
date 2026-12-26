# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Tests for the active-speaker commissioning bundle (jasper/active_speaker/bundles.py)."""

from __future__ import annotations

import errno
import logging
import os
import uuid
from pathlib import Path

import pytest

from jasper.active_speaker import bundles
from jasper.active_speaker import bundles as active_bundles
from jasper.audio_measurement import bundles as shared_bundles
from jasper.audio_measurement.bundles import read_artifact_manifest
from tests._log_events import event_fields
from tests.active_speaker_fixtures import mono_output_topology


def _topology():
    return mono_output_topology(topology_name="Bench mono")


def _open(tmp_path: Path, **kwargs):
    topology = kwargs.pop("topology", None) or _topology()
    return bundles.open_bundle(
        topology,
        calibration_id=kwargs.pop("calibration_id", ""),
        sessions_dir=tmp_path,
        **kwargs,
    )


def _register(bundle_dir: Path) -> dict | None:
    """Write a WAV into the bundle, as a wired take does, then register it."""

    relative = bundles.capture_artifact_relpath("summed", "mono")
    wav = bundle_dir / relative
    wav.parent.mkdir(parents=True, exist_ok=True)
    wav.write_bytes(b"\x00" * 64)
    return bundles.register_capture(bundle_dir, relative_path=relative)


# --------------------------------------------------------------------------
# open_bundle
# --------------------------------------------------------------------------


def test_open_bundle_writes_every_required_info_field(tmp_path: Path) -> None:
    topology = _topology()
    info = _open(tmp_path, topology=topology, calibration_id="mic-1", now=1000.0)

    assert info is not None
    assert info["bundle_schema_version"] == bundles.BUNDLE_SCHEMA_VERSION
    assert info["kind"] == bundles.BUNDLE_KIND
    assert info["session_id"]
    assert len(info["session_id"]) == 12
    assert info["started_at"] == 1000.0
    assert info["state"] == "open"
    assert info["bundle_dir"] == str(tmp_path / info["session_id"])

    fp = info["fingerprints"]
    assert fp["topology_id"] == topology.topology_id
    assert isinstance(fp["topology_fingerprint"], str) and fp["topology_fingerprint"]
    assert fp["output_assignments"] == [
        {"group_id": "mono", "role": "woofer", "physical_output_index": 0},
        {"group_id": "mono", "role": "tweeter", "physical_output_index": 1},
    ]
    assert fp["mic"] == {"calibration_id": "mic-1", "calibration_sha256": None}
    assert fp["build_sha"] is None or isinstance(fp["build_sha"], str)

    assert info["placement"] == {"policy_id": "driver_same_distance_v1"}

    # Persisted to disk, not just returned in-memory.
    on_disk = bundles._read_info(Path(info["bundle_dir"]))
    assert on_disk["session_id"] == info["session_id"]

    assert Path(info["bundle_dir"]).stat().st_mode & 0o7777 == 0o750


def test_open_bundle_info_json_is_a_manifest_artifact(tmp_path: Path) -> None:
    info = _open(tmp_path, calibration_id="")
    bundle_dir = Path(info["bundle_dir"])

    manifest = read_artifact_manifest(bundle_dir)
    assert manifest["bundle_schema_version"] == bundles.BUNDLE_SCHEMA_VERSION
    assert manifest["bundle_schema_version"] == info["bundle_schema_version"]
    paths = {entry["path"] for entry in manifest["artifacts"]}
    assert "info.json" in paths
    entry = next(e for e in manifest["artifacts"] if e["path"] == "info.json")
    assert entry["kind"] == "jts_active_speaker_bundle_info"
    assert len(entry["sha256"]) == 64
    assert entry["byte_size"] == (bundle_dir / "info.json").stat().st_size


def test_an_older_build_can_open_a_new_bundle(tmp_path: Path, monkeypatch) -> None:
    """A rolled-back speaker reads a round only when this file has these exact bytes."""
    monkeypatch.setattr(bundles.uuid, "uuid4", lambda: uuid.UUID("0123456789ab4def8123456789abcdef"))
    info = _open(tmp_path)

    assert (Path(info["bundle_dir"]) / "admission_authority.json").read_bytes() == (
        b'{"admission_artifact_contract_version":1,"bundle_id":"0123456789ab",'
        b'"bundle_kind":"jts_active_speaker_commissioning_bundle",'
        b'"fingerprint":"4e0f2c31410bdc6875426143e56fa042abdae2cdee0432576eb02b7ee1d44e20",'
        b'"kind":"jts_excitation_admission_authority","schema_version":1}'
    )


@pytest.mark.parametrize("before, after", [(0o2750, 0o2750), (0o700, 0o750)])
def test_directory_mode_keeps_an_inherited_setgid_bit(tmp_path: Path, before: int, after: int) -> None:
    directory = tmp_path / "session"
    directory.mkdir()
    # The kernel drops a requested setgid bit when the group is not one of the caller's own.
    os.chown(directory, -1, os.getegid())
    directory.chmod(before)

    bundles.ensure_directory_mode(directory)

    assert directory.stat().st_mode & 0o7777 == after


def test_open_bundle_mints_a_fresh_session_each_call(tmp_path: Path) -> None:
    first = _open(tmp_path)
    second = _open(tmp_path)
    assert first["session_id"] != second["session_id"]


def test_open_bundle_marks_prior_open_bundle_abandoned(tmp_path: Path) -> None:
    first = _open(tmp_path, now=1000.0)
    second = _open(tmp_path, now=2000.0)

    reloaded_first = bundles._read_info(Path(first["bundle_dir"]))
    assert reloaded_first["state"] == "abandoned"
    reloaded_second = bundles._read_info(Path(second["bundle_dir"]))
    assert reloaded_second["state"] == "open"


def test_open_bundle_does_not_abandon_already_applied_bundles(
    tmp_path: Path,
) -> None:
    first = _open(tmp_path, now=1000.0)
    bundles.mark_state(Path(first["bundle_dir"]), "applied")

    _open(tmp_path, now=2000.0)

    reloaded_first = bundles._read_info(Path(first["bundle_dir"]))
    assert reloaded_first["state"] == "applied"


def test_open_bundle_uses_env_sessions_dir_when_no_override(
    tmp_path: Path, monkeypatch
) -> None:
    monkeypatch.setenv("JASPER_ACTIVE_SPEAKER_SESSIONS_DIR", str(tmp_path))
    info = bundles.open_bundle(_topology(), calibration_id="")
    assert info is not None
    assert Path(info["bundle_dir"]).parent == tmp_path


def test_open_bundle_prefers_explicit_calibration_sha_over_lookup(
    tmp_path: Path,
) -> None:
    info = _open(
        tmp_path,
        calibration_id="mic-1",
        mic_calibration_sha256="deadbeef" * 8,
    )
    assert info["fingerprints"]["mic"]["calibration_sha256"] == "deadbeef" * 8


def test_open_bundle_returns_none_and_warns_on_write_failure(
    tmp_path: Path, caplog, monkeypatch
) -> None:
    # A directory permission failure surfaces as an OSError from
    # write_json_artifact -> record_artifact's mkdir/stat; the fail-soft
    # wrapper must swallow it (never blocking the comparison-set flow) and
    # log a WARN event instead of raising.
    sessions_root = tmp_path / "sessions"
    sessions_root.mkdir(mode=0o500)
    try:
        with caplog.at_level(logging.WARNING):
            result = bundles.open_bundle(
                _topology(), calibration_id="", sessions_dir=sessions_root
            )
        assert result is None
        fields = event_fields(caplog, "active_speaker.bundle_write_failed")
        assert fields["op"] == "open_bundle"
    finally:
        sessions_root.chmod(0o700)


@pytest.mark.parametrize("unwritable", ["admission_authority.json", "info.json", "artifact_manifest.json"])
def test_a_failed_open_leaves_no_directory(tmp_path: Path, monkeypatch, unwritable: str) -> None:
    """Retention counts a partial directory, so one left behind costs a finished round."""
    replace = os.replace

    def full_disk(source, target) -> None:
        if Path(target).name == unwritable:
            raise OSError(errno.ENOSPC, "")
        replace(source, target)

    monkeypatch.setattr(os, "replace", full_disk)

    assert _open(tmp_path) is None
    assert list(tmp_path.iterdir()) == []


# --------------------------------------------------------------------------
# mark_state
# --------------------------------------------------------------------------


@pytest.mark.parametrize("state", ["proposal_ready", "closed"])
def test_mark_state_validates_enum(tmp_path: Path, state: str) -> None:
    info = _open(tmp_path)
    bundle_dir = Path(info["bundle_dir"])

    updated = bundles.mark_state(bundle_dir, state)
    assert updated["state"] == state

    with_bad_state = bundles.mark_state(bundle_dir, "not_a_real_state")
    assert with_bad_state is None
    assert bundles._read_info(bundle_dir)["state"] == state


# --------------------------------------------------------------------------
# register_capture
# --------------------------------------------------------------------------


def test_register_capture_enters_the_wav_in_the_manifest_and_leaves_info_alone(
    tmp_path: Path,
) -> None:
    info = _open(tmp_path)
    bundle_dir = Path(info["bundle_dir"])
    before = (bundle_dir / "info.json").read_bytes()

    entry = _register(bundle_dir)

    assert entry is not None
    by_path = {a["path"]: a for a in read_artifact_manifest(bundle_dir)["artifacts"]}
    assert by_path[entry["path"]] == entry
    assert entry["kind"] == "jts_active_speaker_capture_wav"
    assert entry["byte_size"] == (bundle_dir / entry["path"]).stat().st_size
    assert len(entry["sha256"]) == 64
    assert (bundle_dir / "info.json").read_bytes() == before


def test_register_capture_is_fail_soft_when_info_json_is_missing(
    tmp_path: Path, caplog
) -> None:
    """A bundle-dir write failure never blocks the capture path: a directory
    with no info.json has no bundle schema, so the WAV is not entered."""

    bundle_dir = tmp_path / "partial-bundle"
    bundle_dir.mkdir()

    with caplog.at_level(logging.WARNING):
        result = _register(bundle_dir)

    assert result is None
    fields = event_fields(caplog, "active_speaker.bundle_write_failed")
    assert fields["op"] == "register_capture"
    assert not (bundle_dir / "artifact_manifest.json").exists()


# --------------------------------------------------------------------------
# list_bundles / summarize_bundle
# --------------------------------------------------------------------------


def test_list_bundles_sorts_newest_first_and_skips_bad_json(
    tmp_path: Path,
) -> None:
    _open(tmp_path, now=1000.0)
    newest = _open(tmp_path, now=2000.0)
    bad = tmp_path / "bad"
    bad.mkdir()
    (bad / "info.json").write_text("not json")

    found = bundles.list_bundles(tmp_path)

    assert [b["session_id"] for b in found][0] == newest["session_id"]
    assert len(found) == 2  # the malformed dir is skipped


def test_list_bundles_skips_directory_with_no_info_json(tmp_path: Path) -> None:
    _open(tmp_path)
    (tmp_path / "empty-dir").mkdir()

    found = bundles.list_bundles(tmp_path)

    assert len(found) == 1


def test_list_bundles_limits_result_count(tmp_path: Path) -> None:
    for i in range(3):
        _open(tmp_path, now=float(i))

    found = bundles.list_bundles(tmp_path, limit=1)

    assert len(found) == 1


def test_list_bundles_treats_missing_sessions_dir_as_empty(
    tmp_path: Path,
) -> None:
    assert bundles.list_bundles(tmp_path / "missing") == []


def test_summarize_bundle_raises_for_non_directory(tmp_path: Path) -> None:
    from jasper.audio_measurement.bundles import BundleError

    with pytest.raises(BundleError):
        bundles.summarize_bundle(tmp_path / "nope")


# --------------------------------------------------------------------------
# retention
# --------------------------------------------------------------------------


def test_enforce_retention_deletes_oldest_first_by_started_at(
    tmp_path: Path,
) -> None:
    oldest = _open(tmp_path, now=1000.0)
    bundles.mark_state(Path(oldest["bundle_dir"]), "applied")
    middle = _open(tmp_path, now=2000.0)
    bundles.mark_state(Path(middle["bundle_dir"]), "applied")
    newest = _open(tmp_path, now=3000.0)
    bundles.mark_state(Path(newest["bundle_dir"]), "applied")

    bundles.enforce_retention(tmp_path, max_bytes=10**9, max_bundles=2)

    assert not Path(oldest["bundle_dir"]).exists()
    assert Path(middle["bundle_dir"]).exists()
    assert Path(newest["bundle_dir"]).exists()


def test_enforce_retention_counts_and_deletes_partial_dirs(
    tmp_path: Path,
) -> None:
    partial = tmp_path / "partial-session"
    partial.mkdir()

    bundles.enforce_retention(tmp_path, max_bytes=0, max_bundles=0)

    assert not partial.exists()


def test_enforce_retention_never_evicts_the_open_session(
    tmp_path: Path,
) -> None:
    old_applied = _open(tmp_path, now=1000.0)
    bundles.mark_state(Path(old_applied["bundle_dir"]), "applied")
    still_open = _open(tmp_path, now=500.0)  # older by timestamp, but OPEN

    # Aggressive cap that would otherwise evict everything.
    bundles.enforce_retention(tmp_path, max_bytes=1, max_bundles=1)

    assert Path(still_open["bundle_dir"]).exists()
    reloaded = bundles._read_info(Path(still_open["bundle_dir"]))
    assert reloaded["state"] == "open"


def test_enforce_retention_protects_the_single_newest_bundle(
    tmp_path: Path,
) -> None:
    older = _open(tmp_path, now=1000.0)
    bundles.mark_state(Path(older["bundle_dir"]), "applied")
    newest = _open(tmp_path, now=2000.0)
    bundles.mark_state(Path(newest["bundle_dir"]), "applied")

    bundles.enforce_retention(tmp_path, max_bytes=1, max_bundles=1)

    assert not Path(older["bundle_dir"]).exists()
    assert Path(newest["bundle_dir"]).exists()


def test_enforce_retention_respects_env_overrides(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("JASPER_ACTIVE_SPEAKER_SESSIONS_MAX_BUNDLES", "1")
    monkeypatch.setenv("JASPER_ACTIVE_SPEAKER_SESSIONS_MAX_BYTES", str(10**9))
    old = _open(tmp_path, now=1000.0)
    bundles.mark_state(Path(old["bundle_dir"]), "applied")
    newest = _open(tmp_path, now=2000.0)
    bundles.mark_state(Path(newest["bundle_dir"]), "applied")

    bundles.enforce_retention(tmp_path)

    assert not Path(old["bundle_dir"]).exists()
    assert Path(newest["bundle_dir"]).exists()


def test_enforce_retention_is_fail_soft(tmp_path: Path, caplog, monkeypatch) -> None:
    def boom(*_args, **_kwargs):
        raise OSError("disk gone")

    monkeypatch.setattr(bundles, "_iter_retention_dirs", boom)

    with caplog.at_level(logging.WARNING):
        bundles.enforce_retention(tmp_path)  # must not raise

    fields = event_fields(caplog, "active_speaker.bundle_write_failed")
    assert fields["op"] == "enforce_retention"


def test_env_int_falls_back_on_invalid_or_non_positive(monkeypatch) -> None:
    monkeypatch.setenv("JASPER_ACTIVE_SPEAKER_SESSIONS_MAX_BUNDLES", "not-a-number")
    assert bundles._sessions_max_bundles() == bundles.DEFAULT_SESSIONS_MAX_BUNDLES

    monkeypatch.setenv("JASPER_ACTIVE_SPEAKER_SESSIONS_MAX_BUNDLES", "0")
    assert bundles._sessions_max_bundles() == bundles.DEFAULT_SESSIONS_MAX_BUNDLES

    monkeypatch.setenv("JASPER_ACTIVE_SPEAKER_SESSIONS_MAX_BUNDLES", "-4")
    assert bundles._sessions_max_bundles() == bundles.DEFAULT_SESSIONS_MAX_BUNDLES

    monkeypatch.setenv("JASPER_ACTIVE_SPEAKER_SESSIONS_MAX_BUNDLES", "7")
    assert bundles._sessions_max_bundles() == 7


# --------------------------------------------------------------------------
# capture_artifact_relpath
# --------------------------------------------------------------------------


def test_capture_artifact_relpath_shape() -> None:
    path = bundles.capture_artifact_relpath("summed", "mono")
    assert path.startswith("summed/summed_mono_")
    assert path.endswith(".wav")


def test_capture_artifact_relpath_is_unique_per_call() -> None:
    a = bundles.capture_artifact_relpath("summed", "mono")
    b = bundles.capture_artifact_relpath("summed", "mono")
    assert a != b


def test_active_speaker_uses_neutral_manifest_primitives() -> None:
    """Both halves of the contract: the writer AND the reader primitives."""

    assert active_bundles.BundleError is shared_bundles.BundleError
    assert active_bundles.record_artifact is shared_bundles.record_artifact
    assert active_bundles.write_json_artifact is shared_bundles.write_json_artifact
    assert active_bundles.sha256_file is shared_bundles.sha256_file


def test_neutral_relative_artifact_path_is_the_public_reader_guard(
    tmp_path: Path,
) -> None:
    bundle_dir = tmp_path / "bundle"
    bundle_dir.mkdir()

    assert (
        shared_bundles.relative_artifact_path(bundle_dir, "captures/driver.wav")
        == "captures/driver.wav"
    )
    with pytest.raises(shared_bundles.BundleError, match="outside bundle"):
        shared_bundles.relative_artifact_path(bundle_dir, "../outside.wav")
    with pytest.raises(shared_bundles.BundleError, match="cannot list itself"):
        shared_bundles.relative_artifact_path(
            bundle_dir,
            shared_bundles.ARTIFACT_MANIFEST_NAME,
        )


def test_neutral_writer_requires_feature_owned_schema_without_info(
    tmp_path: Path,
) -> None:
    artifact = tmp_path / "capture.wav"
    artifact.write_bytes(b"capture")

    with pytest.raises(shared_bundles.BundleError):
        shared_bundles.record_artifact(tmp_path, artifact, kind="jts_test_capture")
    assert not (tmp_path / shared_bundles.ARTIFACT_MANIFEST_NAME).exists()
