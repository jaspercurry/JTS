# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Tests for jasper/audio_measurement/household_mic.py — the durable record
of the household's remembered measurement microphone (Wave-2 persistence).

Before this module, nothing about the measurement mic survived across
sessions: the capture page's setup validated against a per-run
``setup_binding_id`` and an uploaded calibration carried no serial, so
neither path could ever be found again on a later run. These tests pin the
record's round-trip, its fail-soft behavior on a malformed file, and the
content-hash resolution path that makes an upload (no serial) findable
again.
"""
from __future__ import annotations

import json
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest

from jasper.audio_measurement import calibration
from jasper.audio_measurement import household_mic as hm
from tests._log_events import event_fields, event_records, leaked_lines

SAMPLE_CAL = "20 -1\n100 0\n1000 1\n20000 2\n"


def _store(tmp_path: Path, **overrides) -> calibration.CalibrationRecord:
    kwargs = dict(
        text=SAMPLE_CAL,
        provider="manual_upload",
        model="other",
        label="Lab mic",
        source="uploaded:lab.txt",
        root=tmp_path / "calibrations",
        sign_convention="correction",
    )
    kwargs.update(overrides)
    return calibration.store_calibration(**kwargs)


# --- record round-trip -------------------------------------------------------


def test_household_mic_record_round_trips(tmp_path: Path):
    path = tmp_path / "household_mic.json"
    assert hm.read_household_mic(path=path) is None  # missing file -> None

    record = _store(tmp_path)
    household = hm.household_mic_from_calibration(record, serial="SN-123456")
    hm.write_household_mic(household, path=path)

    loaded = hm.read_household_mic(path=path)
    assert loaded == household
    assert loaded.model_key == "other"
    assert loaded.label == "Lab mic"
    assert loaded.calibration_id == record.calibration_id
    assert loaded.file_sha256 == record.file_sha256
    assert loaded.provider == "manual_upload"
    assert loaded.serial_display == "3456"  # last-4 only, never the raw serial
    assert loaded.updated_at > 0


def test_household_mic_record_never_persists_raw_serial(tmp_path: Path):
    path = tmp_path / "household_mic.json"
    record = _store(tmp_path)
    household = hm.household_mic_from_calibration(record, serial="SECRET-700-1234")
    hm.write_household_mic(household, path=path)

    raw = path.read_text()
    assert "SECRET" not in raw
    assert "700-1234" not in raw
    assert "1234" in raw  # last-4 display form is expected to be present


def test_household_mic_record_mode_0644(tmp_path: Path):
    path = tmp_path / "household_mic.json"
    record = _store(tmp_path)
    hm.write_household_mic(hm.household_mic_from_calibration(record), path=path)
    assert (path.stat().st_mode & 0o777) == 0o644


# --- malformed-file fail-soft -------------------------------------------------


def test_read_household_mic_treats_malformed_json_as_absent(tmp_path: Path, caplog):
    path = tmp_path / "household_mic.json"
    path.write_text("not json at all")
    caplog.set_level(logging.WARNING, logger="jasper.audio_measurement.household_mic")

    assert hm.read_household_mic(path=path) is None
    assert event_records(caplog, "correction.household_mic_invalid")


def test_read_household_mic_treats_wrong_schema_as_absent(tmp_path: Path, caplog):
    path = tmp_path / "household_mic.json"
    path.write_text(json.dumps({"schema": 99, "model_key": "x"}))
    caplog.set_level(logging.WARNING, logger="jasper.audio_measurement.household_mic")

    assert hm.read_household_mic(path=path) is None
    assert event_records(caplog, "correction.household_mic_invalid")


def test_read_household_mic_treats_missing_fields_as_absent(tmp_path: Path):
    path = tmp_path / "household_mic.json"
    path.write_text(json.dumps({"schema": 1, "model_key": ""}))
    assert hm.read_household_mic(path=path) is None


def test_household_mic_record_from_dict_rejects_non_mapping():
    with pytest.raises(ValueError):
        hm.HouseholdMicRecord.from_dict([1, 2, 3])  # type: ignore[arg-type]


# --- serial display -----------------------------------------------------------


@pytest.mark.parametrize(
    "raw,expected",
    [
        (None, None),
        ("", None),
        ("   ", None),
        ("123", "123"),
        ("700-1234", "1234"),
        ("  700 1234  ", "1234"),
    ],
)
def test_serial_display_from_raw(raw, expected):
    assert hm.serial_display_from_raw(raw) == expected


# --- upload findability by content hash --------------------------------------
#
# The low-level `find_stored_calibration_by_content_hash` primitive is pinned
# in tests/test_correction_calibration.py next to its sibling
# `find_stored_calibration`. These tests cover the household-record-level
# resolution built on top of it.


def test_resolve_household_mic_calibration_finds_upload_by_id(tmp_path: Path):
    root = tmp_path / "calibrations"
    record = _store(tmp_path)
    household = hm.household_mic_from_calibration(record)

    resolved = hm.resolve_household_mic_calibration(household, root=root)
    assert resolved is not None
    assert resolved.calibration_id == record.calibration_id


def test_resolve_household_mic_calibration_falls_back_to_content_hash(
    tmp_path: Path,
):
    """If the household record's exact calibration_id can no longer be found
    (e.g. a future ID-scheme change), resolution still succeeds purely from
    the content hash — the additive lookup this feature depends on for
    uploads, which never carry a serial."""
    root = tmp_path / "calibrations"
    record = _store(tmp_path)
    household = hm.household_mic_from_calibration(record)
    # Simulate calibration_id drift: the record on disk is unchanged, but the
    # household pointer no longer matches it by ID.
    stale = hm.HouseholdMicRecord(
        model_key=household.model_key,
        label=household.label,
        calibration_id="some-other-id-that-does-not-exist",
        file_sha256=household.file_sha256,
        orientation=household.orientation,
        provider=household.provider,
        updated_at=household.updated_at,
    )

    resolved = hm.resolve_household_mic_calibration(stale, root=root)
    assert resolved is not None
    assert resolved.calibration_id == record.calibration_id


def test_resolve_household_mic_calibration_returns_none_when_unresolvable(
    tmp_path: Path,
):
    root = tmp_path / "calibrations"
    root.mkdir(parents=True)
    household = hm.HouseholdMicRecord(
        model_key="other",
        label="Lab mic",
        calibration_id="missing-id",
        file_sha256="0" * 64,
        orientation="unknown",
        provider="manual_upload",
        updated_at=1.0,
    )
    assert hm.resolve_household_mic_calibration(household, root=root) is None


def test_resolve_household_mic_calibration_fails_soft_on_corrupt_metadata_file(
    tmp_path: Path,
):
    """A calibration_id lookup can find a FILE with that id but a corrupt/
    incomplete body (e.g. `CalibrationRecord.from_dict` raising `KeyError`
    on a missing field) — this must degrade to the content-hash fallback (or
    None), never raise, since every caller of this function documents it as
    fail-soft."""
    root = tmp_path / "calibrations"
    record = _store(tmp_path, root=root)
    metadata_path = Path(record.metadata_path)
    metadata_path.write_text(json.dumps({"calibration_id": record.calibration_id}))

    household = hm.household_mic_from_calibration(record)
    # The exact-ID lookup hits the corrupt file (KeyError inside
    # CalibrationRecord.from_dict) and must fall through cleanly, not raise.
    assert hm.resolve_household_mic_calibration(household, root=root) is None


# --- the read+resolve step the CLI and spec builders call ---------------------


def test_resolved_household_mic_pairs_the_record_with_its_stored_calibration(
    tmp_path: Path, monkeypatch
):
    """``resolved_household_mic`` is the env-rooted one-step form: it yields the
    pair only while BOTH halves exist, and fail-soft ``None`` once the stored
    calibration the record points at is gone from the store (neither the ID
    lookup nor the content-hash fallback can reach it)."""
    root = tmp_path / "calibrations"
    path = tmp_path / "household_mic.json"
    monkeypatch.setenv("JASPER_CORRECTION_HOUSEHOLD_MIC_PATH", str(path))
    monkeypatch.setenv("JASPER_CORRECTION_CALIBRATION_DIR", str(root))

    assert hm.resolved_household_mic() is None  # no record at all

    record = _store(tmp_path, root=root)
    hm.write_household_mic(
        hm.household_mic_from_calibration(record, serial="SN-123456"), path=path
    )

    resolved = hm.resolved_household_mic()
    assert resolved is not None
    household, stored = resolved
    assert household.calibration_id == record.calibration_id
    assert household.file_sha256 == record.file_sha256
    assert household.model_key == record.model
    assert stored.calibration_id == record.calibration_id
    assert stored.provider == record.provider

    Path(record.metadata_path).unlink()
    assert hm.resolved_household_mic() is None


@pytest.mark.parametrize("source", ["missing", "matched", "mismatched", "curve_only", "missing_file"])
def test_household_sensitivity_requires_a_matching_mic_and_absolute_reference(
    tmp_path, monkeypatch, caplog, source,
):
    path = tmp_path / "household_mic.json"
    monkeypatch.setenv("JASPER_CORRECTION_HOUSEHOLD_MIC_PATH", str(path))
    monkeypatch.setenv("JASPER_CORRECTION_CALIBRATION_DIR", str(tmp_path / "calibrations"))
    if source != "missing":
        record = _store(
            tmp_path,
            model="dayton_imm6" if source == "mismatched" else "minidsp_umik2",
            text=("" if source == "curve_only" else "Sens Factor =-12.07dB, AGain =18dB\n") + SAMPLE_CAL,
        )
        hm.write_household_mic(hm.household_mic_from_calibration(record), path=path)
        if source == "missing_file":
            Path(record.raw_path).unlink()

    sensitivity = hm.resolved_household_sensitivity(SimpleNamespace(model_label="UMIK-2"))

    if source == "matched":
        assert sensitivity == calibration.MicSensitivity(sens_factor_db=-12.07, analog_gain_db=18.0)
    else:
        assert sensitivity is None
    event = "correction.calibration_device_identity_mismatch"
    if source == "mismatched":
        fields = event_fields(caplog, event)
        assert fields["stored_model"] == "dayton_imm6"
        assert fields["device_label"] == "UMIK-2"
        assert event_records(caplog, event)[0].levelno == logging.WARNING
    else:
        assert not event_records(caplog, event)


# --- the one writer: save_household_mic --------------------------------------


def test_household_mic_replaced_on_a_different_model(tmp_path, monkeypatch, caplog):
    """A different mic is never refused: the new success replaces the record
    and says so with the model pair."""
    monkeypatch.setenv("JASPER_CORRECTION_CALIBRATION_DIR", str(tmp_path / "cal"))
    household_path = tmp_path / "household_mic.json"
    monkeypatch.setenv("JASPER_CORRECTION_HOUSEHOLD_MIC_PATH", str(household_path))
    caplog.set_level(logging.INFO, logger=hm.logger.name)

    first = _store(tmp_path, root=tmp_path / "cal")
    hm.save_household_mic(first)
    caplog.clear()

    second = _store(
        tmp_path,
        text="20 -2\n100 0\n1000 2\n",
        model="dayton_imm6",
        label="New lab mic",
        root=tmp_path / "cal",
    )
    hm.save_household_mic(second)

    record = hm.read_household_mic(path=household_path)
    assert record is not None
    assert record.model_key == "dayton_imm6"  # replaced, not merged or refused
    fields = event_fields(caplog, "correction.household_mic_replaced")
    assert fields["old_model"] == "other"
    assert fields["new_model"] == "dayton_imm6"


def test_household_mic_replaced_on_a_different_serial(tmp_path, monkeypatch, caplog):
    """Within one model, a different physical unit (serial_hash) is still a
    mic swap: the record is replaced and household_mic_replaced fires with a
    `changed=serial` discriminator — while the serial hashes themselves stay
    out of the log line."""
    monkeypatch.setenv("JASPER_CORRECTION_CALIBRATION_DIR", str(tmp_path / "cal"))
    household_path = tmp_path / "household_mic.json"
    monkeypatch.setenv("JASPER_CORRECTION_HOUSEHOLD_MIC_PATH", str(household_path))
    caplog.set_level(logging.INFO, logger=hm.logger.name)

    for serial in ("810-1111", "810-2222"):
        record = _store(
            tmp_path,
            text=f"20 -1\n100 0\n1000 1\n# unit {serial}\n",
            provider="minidsp",
            model="minidsp_umik2",
            label="miniDSP UMIK-2",
            source="https://vendor.example/cal.txt",
            serial=serial,
            root=tmp_path / "cal",
        )
        hm.save_household_mic(record, serial=serial)

    stored = hm.read_household_mic(path=household_path)
    assert stored is not None
    assert stored.serial_hash == calibration.serial_hash("810-2222")
    fields = event_fields(caplog, "correction.household_mic_replaced")
    assert fields["changed"] == "serial"
    # Hashes never ride the event line.
    assert leaked_lines(caplog, calibration.serial_hash("810-1111")) == []
    assert leaked_lines(caplog, calibration.serial_hash("810-2222")) == []


def test_household_mic_write_failure_never_blocks_the_calibration(
    tmp_path, monkeypatch, caplog,
):
    """The documented never-block invariant: persisting the household record
    is best-effort. A write failure logs one WARN event and the caller
    continues."""
    monkeypatch.setenv("JASPER_CORRECTION_CALIBRATION_DIR", str(tmp_path / "cal"))
    household_path = tmp_path / "household_mic.json"
    monkeypatch.setenv("JASPER_CORRECTION_HOUSEHOLD_MIC_PATH", str(household_path))
    caplog.set_level(logging.WARNING, logger=hm.logger.name)

    def boom(record, *, path):
        raise OSError("disk full")

    monkeypatch.setattr(hm, "write_household_mic", boom)

    hm.save_household_mic(_store(tmp_path, root=tmp_path / "cal"))

    assert not household_path.exists()
    fields = event_fields(caplog, "correction.household_mic_write_failed")
    assert fields["reason"] == "OSError"


def test_an_unusable_stored_calibration_is_journalled_not_silent(
    tmp_path, caplog,
):
    """The resolver stays fail-soft, and says so: a metadata file it cannot
    use (unreadable under the Pi's root-owned registry, or corrupt) otherwise
    degrades every take to uncalibrated with nothing in the journal."""
    root = tmp_path / "calibrations"
    record = _store(tmp_path)
    Path(record.metadata_path).write_text("{not json")
    caplog.set_level(logging.WARNING, logger=hm.logger.name)

    resolved = hm.resolve_household_mic_calibration(
        hm.household_mic_from_calibration(record), root=root,
    )

    assert resolved is None
    fields = event_fields(caplog, "correction.calibration_unresolvable")
    assert fields["reason"] == json.JSONDecodeError.__name__
    assert fields["path"] == str(root)
