# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""A damaged state file reads as its reader's default, so it stops no daemon and
no page. One row for each reader that parses its own file."""
from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from jasper.active_speaker.rear.audition import read_audition_state
from jasper.active_speaker.tune.applied import load_applied_baseline_profile_state
from jasper.active_speaker.declaration.draft import load_design_draft
from jasper.active_speaker.capture.session_volume import SessionVolumePlan
from jasper.audio_measurement.bundles import (
    ARTIFACT_MANIFEST_NAME,
    BundleError,
    read_artifact_manifest,
)
from jasper.control.handlers.system import _read_diagnostics_snapshot
from jasper.local_sources.spotify_accounts import Registry
from jasper.mics.mute_persistence import read_mic_muted
from jasper.mux import Mux
from jasper.tools.google_creds import GoogleAccount, load_credentials
from jasper.volume.volume_persistence import VolumePersistence
from jasper.web import correction_crossover_v2_state


def _google_token(path: Path) -> str | None:
    account = GoogleAccount(name="jasper", token_path=str(path))
    return asyncio.run(load_credentials(
        account, client_id="", client_secret="", http=None,  # type: ignore[arg-type]
    ))


def _crossover_state(path: Path) -> dict | None:
    correction_crossover_v2_state.set_state_path_for_tests(path)
    try:
        return correction_crossover_v2_state.load_v2_state()
    finally:
        correction_crossover_v2_state.set_state_path_for_tests(None)


def _bundle_manifest(path: Path) -> None:
    with pytest.raises(BundleError):
        read_artifact_manifest(path.parent)


@pytest.mark.parametrize("content", [
    pytest.param(b"{not json", id="not_json"),
    pytest.param(b"\xff\xfe\x80", id="not_utf8"),
])
@pytest.mark.parametrize(("read", "default"), [
    pytest.param(lambda p: Mux(mode_state_path=str(p))._manual_source, None, id="mux_start"),
    pytest.param(read_mic_muted, False, id="mic_mute"),
    pytest.param(lambda p: VolumePersistence(p).load(), None, id="volume"),
    pytest.param(lambda p: Registry.load(str(p)).accounts, [], id="accounts"),
    pytest.param(_google_token, None, id="google_token"),
    pytest.param(read_audition_state, None, id="audition"),
    pytest.param(load_applied_baseline_profile_state, None, id="applied_profile"),
    pytest.param(lambda p: load_design_draft(p)["status"], "unreadable", id="design_draft"),
    pytest.param(
        lambda p: SessionVolumePlan(state_path=p).unresolved_volume_safety["reason"],
        "session_volume_state_unreadable", id="session_volume",
    ),
    pytest.param(_crossover_state, None, id="crossover_state"),
    pytest.param(
        lambda p: _read_diagnostics_snapshot(str(p), ttl_seconds=60)[0], None, id="doctor_report",
    ),
    pytest.param(_bundle_manifest, None, id="bundle_manifest"),
])
def test_a_damaged_state_file_reads_as_the_default(tmp_path, read, default, content):
    path = tmp_path / ARTIFACT_MANIFEST_NAME
    path.write_bytes(content)
    assert read(path) == default
