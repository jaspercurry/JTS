# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from jasper.volume.volume_curve import db_to_percent, percent_to_db
from jasper.camilla.volume_floor import DEFAULT_VOLUME_FLOOR_DB, VOLUME_CEILING_DB
from jasper.volume.volume_persistence import (
    VolumePersistence,
    VolumeRecord,
    regress_listening_level_if_stale,
)


# ---------- helpers --------------------------------------------------------

def _path(tmp_path, name="speaker_volume.json"):
    return str(tmp_path / name)


# ---------- mapping --------------------------------------------------------

def test_percent_dbfs_round_trip():
    for p in [0, 10, 25, 50, 75, 90, 100]:
        assert db_to_percent(percent_to_db(p)) == p


def test_percent_clamps():
    assert db_to_percent(DEFAULT_VOLUME_FLOOR_DB - 50) == 0
    assert db_to_percent(VOLUME_CEILING_DB + 50) == 100
    assert percent_to_db(-100) == DEFAULT_VOLUME_FLOOR_DB
    assert percent_to_db(200) == VOLUME_CEILING_DB


# ---------- write / read --------------------------------------------------

def test_load_missing_returns_none(tmp_path):
    p = VolumePersistence(_path(tmp_path))
    assert p.load() is None


def test_save_now_then_load(tmp_path):
    p = VolumePersistence(_path(tmp_path))
    p.save_now(-22.5)
    rec = p.load()
    assert rec is not None
    assert rec.main_volume_db == -22.5


def test_atomic_no_partial_file(tmp_path):
    """No `.tmp` file should remain after a successful save."""
    path = _path(tmp_path)
    p = VolumePersistence(path)
    p.save_now(-10.0)
    leftover = list(tmp_path.glob(".speaker_volume.*.tmp"))
    assert leftover == []


def test_save_writes_mode_0660(tmp_path):
    """speaker_volume.json is group-rw so the non-root jasper-voice / jasper-mux (group
    `jasper`) and jasper-control all converge on it. Group write — not just read — is
    required because all three rewrite it."""
    import os
    import stat

    path = _path(tmp_path)
    VolumePersistence(path).save_now(-15.0)
    assert stat.S_IMODE(os.stat(path).st_mode) == 0o660


def test_load_rejects_out_of_range(tmp_path):
    path = tmp_path / "speaker_volume.json"
    path.write_text(json.dumps({
        "version": 1,
        "main_volume_db": 50.0,  # absurdly high
        "updated_at": "2026-01-01T00:00:00Z",
    }))
    assert VolumePersistence(str(path)).load() is None


def test_load_ignores_retired_loudness_anchor_fields(tmp_path):
    path = tmp_path / "speaker_volume.json"
    path.write_text(json.dumps({
        "version": 2,
        "main_volume_db": -20.0,
        "loudness_anchor_dbfs": -28.0,
        "loudness_anchor_updated_at": "2026-05-05T10:00:00Z",
        "updated_at": "2026-05-05T10:00:00Z",
    }))
    p = VolumePersistence(str(path))

    rec = p.load()
    assert rec is not None
    p.save_now(rec.main_volume_db)
    rewritten = json.loads(path.read_text())

    assert rec.main_volume_db == -20.0
    assert "loudness_anchor_dbfs" not in rewritten
    assert "loudness_anchor_updated_at" not in rewritten


@pytest.mark.parametrize(("spare", "level"), [
    pytest.param({"revision": 8, "listening_level": 20}, 20, id="newer-although-its-clock-is-behind"),
    pytest.param({"revision": 8, "listening_level": 80}, 80, id="newer-and-louder"),
    pytest.param({"revision": 6, "listening_level": 20}, 50, id="older"),
    pytest.param({"revision": 7, "listening_level": 20}, 20, id="tie-quieter"),
    pytest.param({"revision": 7, "listening_level": 80}, 50, id="tie-louder"),
    pytest.param({"revision": 7, "listening_level": 80, "pre_mute_level": 80, "mute_token": "m"}, 80, id="tie-muted"),
    pytest.param({"revision": "damaged", "listening_level": 20}, 50, id="damaged-revision"),
    pytest.param({"main_volume_db": 50.0, "revision": 8}, 50, id="damaged"),
    pytest.param({"updated_at": 1, "revision": 8}, 50, id="time-is-not-text"),
])
def test_the_newer_of_the_card_and_the_spare_record_answers(tmp_path, monkeypatch, spare, level):
    monkeypatch.setattr(VolumePersistence, "SPARE_DIR", tmp_path / "ram")
    for path, fields in [
        (tmp_path / "card.json", {"revision": 7, "listening_level": 50, "updated_at": "2026-05-05T10:00:00Z"}),
        (tmp_path / "ram" / "card.json", {"updated_at": "2026-05-05T09:00:00Z", **spare}),
    ]:
        path.parent.mkdir(exist_ok=True)
        path.write_text(json.dumps({"main_volume_db": -20.0, **fields}))

    persistence = VolumePersistence(str(tmp_path / "card.json"))
    record = persistence.load()
    assert (record.listening_level, record.pre_mute_level) == (level, spare.get("pre_mute_level"))

    # The card takes the next record, and its revision tops both.
    persistence.save_now(-10.0)
    assert not list((tmp_path / "ram").iterdir())
    assert json.loads(persistence.path.read_text())["revision"] == max(7, record.revision) + 1


def test_a_card_write_between_the_two_reads_does_not_bring_back_the_old_level(tmp_path, monkeypatch):
    """A duck release reads the record without a lock, and would land the fader on it."""
    monkeypatch.setattr(VolumePersistence, "SPARE_DIR", tmp_path / "ram")
    writer = VolumePersistence(_path(tmp_path))
    writer.save_listening_level(60)
    (tmp_path / "ram").mkdir()
    (tmp_path / "ram" / writer.path.name).write_text(
        json.dumps({"revision": 2, "main_volume_db": -40.0, "listening_level": 20}))
    real_read = Path.read_text

    def read_then_write(path, **kwargs):
        text = real_read(path, **kwargs)
        monkeypatch.setattr(Path, "read_text", real_read)
        writer.save_listening_level(20)
        return text

    monkeypatch.setattr(Path, "read_text", read_then_write)

    assert VolumePersistence(_path(tmp_path)).load().listening_level == 20


def test_load_handles_missing_field(tmp_path):
    path = tmp_path / "speaker_volume.json"
    path.write_text(json.dumps({"version": 1}))
    assert VolumePersistence(str(path)).load() is None


# ---------- cross-daemon operation lease ---------------------------------


async def test_operation_lock_timeout_propagates(tmp_path, monkeypatch):
    class TimeoutLock:
        def __enter__(self):
            raise TimeoutError("busy")

        def __exit__(self, exc_type, exc, traceback):
            raise AssertionError("a lock that never acquired cannot release")

    monkeypatch.setattr(
        "jasper.platform.atomic_io.advisory_file_lock",
        lambda *args, **kwargs: TimeoutLock(),
    )
    persistence = VolumePersistence(_path(tmp_path))

    with pytest.raises(TimeoutError, match="busy"):
        async with persistence.operation_lock():
            pass


# ---------- regression ----------------------------------------------------

NOW = datetime(2026, 5, 5, 10, 0, 0, tzinfo=timezone.utc)


# ---------- listening_level (schema v2) -----------------------------------
def test_save_listening_level_round_trip(tmp_path):
    p = VolumePersistence(_path(tmp_path))
    p.save_listening_level(70)
    rec = p.load()
    assert rec is not None
    assert rec.listening_level == 70
    assert rec.last_used_at is not None


def test_save_listening_level_clamps(tmp_path):
    p = VolumePersistence(_path(tmp_path))
    p.save_listening_level(150)
    rec = p.load()
    assert rec.listening_level == 100
    p.save_listening_level(-50)
    rec = p.load()
    assert rec.listening_level == 0


def test_save_listening_level_without_main_volume_derives_it(tmp_path):
    """Coordinator may write listening_level without prior save_now —
    main_volume_db should be derived from listening_level so the
    file stays coherent for diagnostics and external schema readers."""
    p = VolumePersistence(_path(tmp_path))
    p.save_listening_level(50)
    rec = p.load()
    assert rec is not None
    assert rec.main_volume_db == round(percent_to_db(50), 2)


def test_save_listening_level_no_user_change_preserves_last_used_at(tmp_path):
    """Boot-time restore writes listening_level but should NOT bump
    last_used_at — otherwise every reboot resets the staleness clock
    and yesterday's bedtime 90% never gets clamped down."""
    p = VolumePersistence(_path(tmp_path))
    # Seed with an old timestamp.
    old_ts = datetime(2026, 1, 1, tzinfo=timezone.utc)
    p._current_main_volume_db = -25.0
    p._current_listening_level = 70
    p._current_last_used_at = old_ts
    p._write_full()

    p.save_listening_level(70, mark_user_change=False)
    rec = p.load()
    assert rec is not None
    assert rec.last_used_at is not None
    assert abs((rec.last_used_at - old_ts).total_seconds()) < 1.0


# ---------- regress_listening_level_if_stale -------------------------------


def test_regress_listening_level_first_boot():
    pct, reason = regress_listening_level_if_stale(
        None, first_boot_default_pct=42,
    )
    assert pct == 42
    assert "first-boot" in reason


def test_regress_listening_level_fresh_unchanged():
    rec = VolumeRecord(
        main_volume_db=percent_to_db(85),
        updated_at=NOW - timedelta(seconds=60),
        listening_level=85,
        last_used_at=NOW - timedelta(seconds=60),
    )
    pct, reason = regress_listening_level_if_stale(
        rec, now=NOW, stale_after_sec=1800.0,
    )
    assert pct == 85
    assert "regressed" not in reason


def test_regress_listening_level_stale_high_clamped():
    rec = VolumeRecord(
        main_volume_db=percent_to_db(90),
        updated_at=NOW - timedelta(hours=12),
        listening_level=90,
        last_used_at=NOW - timedelta(hours=12),
    )
    pct, reason = regress_listening_level_if_stale(
        rec, now=NOW, safe_high_pct=70,
    )
    assert pct == 70
    assert "regressed down" in reason


def test_regress_listening_level_stale_low_clamped():
    rec = VolumeRecord(
        main_volume_db=percent_to_db(5),
        updated_at=NOW - timedelta(hours=12),
        listening_level=5,
        last_used_at=NOW - timedelta(hours=12),
    )
    pct, reason = regress_listening_level_if_stale(
        rec, now=NOW, safe_low_pct=20,
    )
    assert pct == 20
    assert "regressed up" in reason


def test_regress_listening_level_stale_safe_unchanged():
    rec = VolumeRecord(
        main_volume_db=percent_to_db(45),
        updated_at=NOW - timedelta(hours=12),
        listening_level=45,
        last_used_at=NOW - timedelta(hours=12),
    )
    pct, reason = regress_listening_level_if_stale(
        rec, now=NOW, safe_low_pct=20, safe_high_pct=70,
    )
    assert pct == 45
    assert "within safe band" in reason
    assert "regressed" not in reason


def test_regress_listening_level_exact_stale_boundary_clamps():
    rec = VolumeRecord(
        main_volume_db=percent_to_db(95),
        updated_at=NOW - timedelta(seconds=1800),
        listening_level=95,
        last_used_at=NOW - timedelta(seconds=1800),
    )
    pct, reason = regress_listening_level_if_stale(
        rec, now=NOW, stale_after_sec=1800.0, safe_high_pct=70,
    )
    assert pct == 70
    assert "regressed down" in reason


def test_regress_listening_level_uses_last_used_at_not_updated_at():
    """When both timestamps exist, last_used_at is the staleness anchor
    (it's "when did the user actually move the slider", not "when did
    the daemon last write the file")."""
    rec = VolumeRecord(
        main_volume_db=percent_to_db(90),
        updated_at=NOW - timedelta(seconds=60),  # daemon wrote recently
        listening_level=90,
        last_used_at=NOW - timedelta(hours=12),  # user touched it long ago
    )
    pct, _ = regress_listening_level_if_stale(
        rec, now=NOW, stale_after_sec=1800.0, safe_high_pct=70,
    )
    # Stale via last_used_at → clamped to 70
    assert pct == 70


def test_regress_listening_level_falls_back_to_updated_at_if_no_last_used():
    """Boot-written records have no last_used_at; fallback to updated_at."""
    rec = VolumeRecord(
        main_volume_db=percent_to_db(90),
        updated_at=NOW - timedelta(hours=12),
        listening_level=90,
        last_used_at=None,
    )
    pct, _ = regress_listening_level_if_stale(
        rec, now=NOW, stale_after_sec=1800.0, safe_high_pct=70,
    )
    assert pct == 70


# ---------- pre_mute_level persistence ------------------------------------

def test_pre_mute_level_round_trip(tmp_path):
    """Persisting pre_mute_level lets a per-request coordinator (e.g.
    jasper-control building one per HTTP call) see prior mute state."""
    p = VolumePersistence(_path(tmp_path))
    p.save_listening_level(70)
    p.save_mute_state(70, "mute-round-trip")
    rec = p.load()
    assert rec is not None
    assert rec.pre_mute_level == 70
    assert rec.mute_token == "mute-round-trip"


def test_mute_state_partial_update_bootstraps_from_existing_file(tmp_path):
    """A fresh process preserves the record while adding its mute latch."""
    path = _path(tmp_path)
    VolumePersistence(path).save_listening_level(70)
    fresh_writer = VolumePersistence(path)

    fresh_writer.save_mute_state(70, "cross-process-mute")

    rec = VolumePersistence(path).load()
    assert rec is not None
    assert rec.listening_level == 70
    assert rec.pre_mute_level == 70
    assert rec.mute_token == "cross-process-mute"


def test_pre_mute_level_clear(tmp_path):
    """save_mute_state(None, None) drops the field from disk so a fresh
    read sees pre_mute=None (the unmuted state)."""
    p = VolumePersistence(_path(tmp_path))
    p.save_listening_level(70)
    p.save_mute_state(70, "mute-to-clear")
    p.save_mute_state(None, None)
    rec = p.load()
    assert rec is not None
    assert rec.pre_mute_level is None
    assert rec.mute_token is None


def test_pre_mute_level_clamps(tmp_path):
    p = VolumePersistence(_path(tmp_path))
    p.save_listening_level(50)
    p.save_mute_state(150, "mute-clamped")
    rec = p.load()
    assert rec.pre_mute_level == 100


def test_pre_mute_preserved_across_partial_updates(tmp_path):
    """Saving listening_level shouldn't clobber a previously persisted
    pre_mute (the field is independent state set by mute())."""
    p = VolumePersistence(_path(tmp_path))
    p.save_listening_level(70)
    p.save_mute_state(70, "mute-preserved")
    # Independent listening_level update (e.g., observer-driven write
    # while still muted) must preserve pre_mute.
    p.save_listening_level(0)
    rec = p.load()
    assert rec is not None
    assert rec.pre_mute_level == 70
    assert rec.mute_token == "mute-preserved"
    assert rec.listening_level == 0


def test_stale_writer_cannot_erase_newer_mute_transition(tmp_path):
    """Every partial write merges from disk under the cross-process lock."""
    path = _path(tmp_path)
    stale_writer = VolumePersistence(path)
    newer_writer = VolumePersistence(path)
    stale_writer.save_listening_level(60)
    assert stale_writer.load() is not None

    newer_writer.save_mute_state(60, "newer-mute")
    stale_writer.save_listening_level(60)

    rec = VolumePersistence(path).load()
    assert rec is not None
    assert rec.pre_mute_level == 60
    assert rec.mute_token == "newer-mute"


def test_stale_main_volume_writer_preserves_newer_mute_transition(tmp_path):
    path = _path(tmp_path)
    stale_writer = VolumePersistence(path)
    newer_writer = VolumePersistence(path)
    stale_writer.save_listening_level(60)
    assert stale_writer.load() is not None

    newer_writer.save_mute_state(60, "newer-mute")
    stale_writer.save_now(percent_to_db(25))

    rec = VolumePersistence(path).load()
    assert rec is not None
    assert rec.main_volume_db == pytest.approx(percent_to_db(25), abs=0.01)
    assert rec.pre_mute_level == 60
    assert rec.mute_token == "newer-mute"


@pytest.mark.parametrize(
    ("fields", "loads_as", "boots_at"),
    [
        pytest.param(
            {"listening_level": 60, "pre_mute_level": 60, "mute_token": "m"},
            (60, 60, "m"), 60, id="latch_with_token",
        ),
        pytest.param(
            {"listening_level": 60, "pre_mute_level": 60},
            (60, None, None), 60, id="latch_without_token",
        ),
        pytest.param(
            {"listening_level": 60, "pre_mute_level": 60, "mute_token": ""},
            (60, None, None), 60, id="latch_with_invalid_token",
        ),
        pytest.param(
            {"listening_level": 60, "mute_token": "m"},
            (60, None, None), 60, id="token_without_latch",
        ),
        pytest.param(
            {"listening_level": 60, "pre_mute_level": -5, "mute_token": "m"},
            (60, None, None), 60, id="latch_level_out_of_range",
        ),
        pytest.param({}, (None, None, None), 42, id="v1_without_listening_level"),
        pytest.param(
            {"listening_level": 250}, (None, None, None), 42,
            id="listening_level_out_of_range",
        ),
    ],
)
def test_record_shape_loads_as_and_boots_at(tmp_path, fields, loads_as, boots_at):
    """A mute latch is its restore level plus its token; half of one loads
    unmuted. A record without a valid listening_level boots at the default."""
    path = tmp_path / "speaker_volume.json"
    path.write_text(json.dumps({
        "main_volume_db": -20.0,
        "updated_at": "2026-05-05T09:59:00Z",
        **fields,
    }))

    rec = VolumePersistence(str(path)).load()

    assert rec is not None
    assert (rec.listening_level, rec.pre_mute_level, rec.mute_token) == loads_as
    level, _ = regress_listening_level_if_stale(
        rec, now=NOW, first_boot_default_pct=42,
    )
    assert level == boots_at


def test_save_mute_state_works_on_fresh_persistence(tmp_path):
    """save_mute_state called before any save_listening_level needs to
    bootstrap a coherent file — the persistence has no main_volume yet
    at that point."""
    p = VolumePersistence(_path(tmp_path))
    p.save_mute_state(50, None)  # No prior state — should be a no-op or no-crash.
