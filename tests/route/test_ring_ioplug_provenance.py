# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""The build record of the ring plugin, and the doctor row that reads it."""

from __future__ import annotations

import hashlib

import pytest

from jasper.cli.doctor import audio_runtime_ring
from jasper.route import ring_assets

PLUGIN = b"\x7fELF the plugin on disk"


def _record(sha: str) -> bytes:
    return f"# installer-written\n{ring_assets.RING_PROVENANCE_SHA_KEY}={sha}\n".encode()


@pytest.fixture
def plugin_dir(monkeypatch, tmp_path):
    """An installed plugin without a record."""
    directory = tmp_path / "alsa-lib"
    directory.mkdir()
    (directory / ring_assets.RING_IOPLUG_SO).write_bytes(PLUGIN)
    monkeypatch.setattr(ring_assets, "RING_ALSA_PLUGIN_DIR", str(directory))
    monkeypatch.setattr(audio_runtime_ring, "_JTS_RING_ALSA_PLUGIN_DIR", str(directory))
    monkeypatch.setattr(ring_assets, "RING_IOPLUG_PROVENANCE", str(tmp_path / "record"))
    return directory


def test_the_plugin_dir_is_resolved_at_call_time_not_bound_at_import(plugin_dir):
    assert ring_assets.ring_ioplug_so_path() == str(plugin_dir / ring_assets.RING_IOPLUG_SO)
    assert ring_assets.ring_asset_presence().so_present is True
    assert ring_assets.ring_ioplug_so_sha256() == hashlib.sha256(PLUGIN).hexdigest()


@pytest.mark.parametrize(("record", "status", "reason"), [
    (_record(hashlib.sha256(PLUGIN).hexdigest()), "ok", ""),
    # The installer deletes the record when the build fails, and the old plugin stays.
    (None, "fail", audio_runtime_ring.REASON_RING_IOPLUG_UNVOUCHED),
    (_record(""), "fail", audio_runtime_ring.REASON_RING_IOPLUG_UNVOUCHED),
    (b"\x00\xff not= even ==text\n", "fail", audio_runtime_ring.REASON_RING_IOPLUG_UNVOUCHED),
    (_record(hashlib.sha256(b"another plugin").hexdigest()), "fail", audio_runtime_ring.REASON_RING_IOPLUG_STALE),
], ids=["matches", "no-record", "no-sha", "garbage", "another-plugin"])
def test_the_doctor_fails_a_plugin_that_the_last_good_build_did_not_install(
        plugin_dir, tmp_path, record, status, reason):
    if record is not None:
        (tmp_path / "record").write_bytes(record)

    result = audio_runtime_ring.check_ring_ioplug_provenance()

    assert (result.status, result.reason) == (status, reason)


def test_an_absent_plugin_is_left_to_the_platform_row(plugin_dir):
    (plugin_dir / ring_assets.RING_IOPLUG_SO).unlink()

    result = audio_runtime_ring.check_ring_ioplug_provenance()

    assert (result.status, result.reason) == ("skipped", audio_runtime_ring.REASON_RING_IOPLUG_ABSENT)
