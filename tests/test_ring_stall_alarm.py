# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from types import SimpleNamespace

import pytest

from jasper.cli.doctor import audio_runtime_ring
from jasper.fanin import ring_header
from jasper.route import ring_assets
from tests.test_ring_header import _FRESH, _NOW_NS, _PRIMING_BUDGET, _STALE, _ring

# --- the doctor surface ------------------------------------------------------


@pytest.mark.parametrize(
    ("header", "warns"),
    [
        pytest.param({"reader_pid": 2, "reader_hb": _STALE}, True, id="wedged"),
        pytest.param({"write_seq": _PRIMING_BUDGET + 1}, True, id="never_attached"),
        pytest.param({"reader_hb": _STALE}, True, id="closed_and_did_not_return"),
        pytest.param({"reader_hb": _FRESH}, False, id="closed_inside_the_window"),
        pytest.param({"write_seq": 3}, False, id="starting"),
        pytest.param({"reader_pid": 2, "reader_hb": _FRESH}, False, id="flowing"),
    ],
)
def test_the_doctor_warns_only_on_a_reader_gone_for_a_window(
    tmp_path, monkeypatch, header, warns
):
    """A CamillaDSP restart closes its reader cleanly: a doctor run just after a
    deploy must not read that as lost audio."""
    ring = _ring(tmp_path, writer_pid=1, writer_hb=_FRESH, **header)
    monkeypatch.setattr(
        ring_header, "time", SimpleNamespace(monotonic_ns=lambda: _NOW_NS)
    )
    monkeypatch.setattr(ring_assets, "RING_A_PROGRAM_FILE", str(tmp_path / "absent-a"))
    monkeypatch.setattr(ring_assets, "RING_B_CONTENT_FILE", str(tmp_path / "absent-b"))
    monkeypatch.setattr(ring_assets, "RING_ACTIVE_CONTENT_FILE", ring)
    result = audio_runtime_ring.check_ring_reader_stall()
    assert (result.status, result.reason) == (
        ("warn", audio_runtime_ring.REASON_RING_READER_STALLED)
        if warns
        else ("ok", "")
    )


def test_the_doctor_check_is_silent_on_an_unarmed_box(tmp_path, monkeypatch):
    """Every box in the fleet today has no ring files at all."""
    for attr in (
        "RING_A_PROGRAM_FILE",
        "RING_B_CONTENT_FILE",
        "RING_ACTIVE_CONTENT_FILE",
    ):
        monkeypatch.setattr(ring_assets, attr, str(tmp_path / f"absent-{attr}"))
    result = audio_runtime_ring.check_ring_reader_stall()
    assert result.status == "skipped"
    assert result.reason == audio_runtime_ring.REASON_RING_READER_NO_LIVE_RING


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(pytest.main([__file__]))
