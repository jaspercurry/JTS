# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

from types import SimpleNamespace

import pytest

from jasper.cli.doctor import audio_runtime_ring
from jasper.fanin import ring_header
from jasper.route import ring_assets
from tests.fanin.test_ring_header import _FRESH, _NOW_NS, _PRIMING_BUDGET, _STALE, _ring

# --- the doctor surface ------------------------------------------------------


_REASONS = {
    "warn": audio_runtime_ring.REASON_RING_READER_STALLED,
    "ok": "",
    "skipped": audio_runtime_ring.REASON_RING_READER_NO_LIVE_RING,
}


@pytest.mark.parametrize(
    ("header", "status"),
    [
        pytest.param({"reader_pid": 2, "reader_hb": _STALE}, "warn", id="wedged"),
        pytest.param({"write_seq": _PRIMING_BUDGET + 1}, "warn", id="never_attached"),
        pytest.param({"reader_hb": _STALE}, "warn", id="closed_and_did_not_return"),
        pytest.param({"reader_hb": _FRESH}, "ok", id="closed_inside_the_window"),
        pytest.param({"write_seq": 3}, "ok", id="starting"),
        pytest.param({"reader_pid": 2, "reader_hb": _FRESH}, "ok", id="flowing"),
        pytest.param({"writer_hb": _STALE}, "skipped", id="idle"),
        pytest.param({"magic": 0xDEADBEEF}, "skipped", id="torn"),
        pytest.param(None, "skipped", id="absent"),
    ],
)
def test_the_doctor_warns_only_on_a_reader_gone_for_a_window(
    tmp_path, monkeypatch, header, status
):
    """A CamillaDSP restart closes its reader cleanly: a doctor run just after a
    deploy must not read that as lost audio. A ring that nobody writes, or that
    cannot be read, is not judged at all."""
    ring = str(tmp_path / "absent-active")
    if header is not None:
        ring = _ring(tmp_path, **{"writer_pid": 1, "writer_hb": _FRESH, **header})
    monkeypatch.setattr(
        ring_header, "time", SimpleNamespace(monotonic_ns=lambda: _NOW_NS)
    )
    monkeypatch.setattr(ring_assets, "RING_A_PROGRAM_FILE", str(tmp_path / "absent-a"))
    monkeypatch.setattr(ring_assets, "RING_B_CONTENT_FILE", str(tmp_path / "absent-b"))
    monkeypatch.setattr(ring_assets, "RING_ACTIVE_CONTENT_FILE", ring)
    result = audio_runtime_ring.check_ring_reader_stall()
    assert (result.status, result.reason) == (status, _REASONS[status])


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(pytest.main([__file__]))
