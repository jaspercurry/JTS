# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""``jts-tune setup``: the microphone's calibration, the rig geometry, and what Save to speaker applies (ADR-0460)."""
from __future__ import annotations

import io
import json
import os
import shlex
from pathlib import Path
from typing import Any

import pytest

from jasper.active_speaker.run import wizard_client
from jasper.active_speaker.answer_schemas import ANSWER_SCHEMAS
from jasper.active_speaker.tuning_calls import BIN, TUNE
from jasper.audio_measurement.mic import calibration
from jasper.audio_measurement.mic.household import read_household_mic
from jasper.audio_measurement.geometry.rig import DeclaredGeometry
from jasper.cli import _refusal, _vendor_calibration, basic_profile, mic_calibration, tune

SAMPLE_CAL = "20 -1\n100 0\n1000 1\n"
_FINGERPRINT = "a" * 64
_PROFILE = {
    "status": "ready_to_apply", "candidate_fingerprint": _FINGERPRINT, "tuning_owner": "manual",
    "linearization": {}, "blend_correction": [],
    "corrections": {"tweeter": {"gain_db": -4.5, "delay_ms": 0.35, "inverted": True},
                    "woofer": {"gain_db": 0.0, "delay_ms": 0.0, "inverted": False}},
    "issues": [{"severity": "warning", "code": "driver_gain_derived_from_sensitivity", "message": "interim trim"}],
}


@pytest.fixture(autouse=True)
def store(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The microphone record and calibration store under tmp_path; the record path is returned."""
    record_path = tmp_path / "household_mic.json"
    monkeypatch.setenv("JASPER_CORRECTION_HOUSEHOLD_MIC_PATH", str(record_path))
    monkeypatch.setenv("JASPER_CORRECTION_CALIBRATION_DIR", str(tmp_path / "cal"))
    return record_path


def _run(argv: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, dict[str, Any]]:
    code = tune.main(["setup", *argv])
    return code, json.loads(capsys.readouterr().out)


def _parses(call: str) -> None:
    """A printed call runs through ``jts-tune``'s own parser, with a number for each one the person measures."""
    words = ["1" if word in ("<m>", "<mm>", "<degrees>") else word for word in shlex.split(call)]
    assert words[:2] == ["sudo", f"{BIN}/{TUNE}"]
    tune.build_parser().parse_args(words[2:])


class _Response(io.BytesIO):
    status = 200


class _Opener:
    """The wizard's transport: one canned body for every path; every request it saw."""

    def __init__(self, body: str) -> None:
        self.body, self.requests = body.encode(), []

    def open(self, request, timeout=None):
        self.requests.append(request)
        return _Response(self.body)


def _profile_opener(monkeypatch: pytest.MonkeyPatch, body: str) -> _Opener:
    opener = _Opener(body)
    real = wizard_client.WizardClient

    monkeypatch.setattr(basic_profile, "WizardClient", lambda **kwargs: real(**kwargs, opener=opener))
    return opener


def _upload(tmp_path: Path, capsys) -> None:
    path = tmp_path / "lab.txt"
    path.write_text(SAMPLE_CAL)
    assert tune.main(["setup", "mic", "upload", str(path)]) == _refusal.EXIT_OK
    capsys.readouterr()


_GEOMETRY = ["--speaker-height-m", "0.84", "--mic-height-m", "0.5", "--distance-m", "1.2"]


@pytest.mark.parametrize("argv", [
    ["mic", "models"], ["mic", "show"], ["mic", "upload", "{cal}"],
    ["geometry", "set", *_GEOMETRY, "--path", "{geo}"], ["geometry", "show", "--path", "{geo}"],
    ["profile", "--hostname", "jts3.local"],
])
def test_every_setup_verb_answers_the_envelope_with_calls_that_parse(argv, tmp_path, monkeypatch, capsys):
    (tmp_path / "cal.txt").write_text(SAMPLE_CAL)
    _upload(tmp_path, capsys)
    DeclaredGeometry(speaker_height_m=0.9, mic_height_m=0.9, distance_m=1.0).save(tmp_path / "geo.json")
    _profile_opener(monkeypatch, json.dumps(_PROFILE))

    code, answer = _run([word.format(cal=tmp_path / "cal.txt", geo=tmp_path / "geo.json") for word in argv], capsys)

    assert code == _refusal.EXIT_OK
    assert {"view", "schema", "subject", "parameters", "next"} <= answer.keys() and "status" not in answer
    assert answer["schema"] in ANSWER_SCHEMAS.values()
    assert answer["next"]
    for entry in answer["next"]:
        _parses(entry["call"])


@pytest.mark.parametrize("gap_in", [0, 8])
def test_geometry_set_then_show_gives_the_numbers_with_units_and_the_owner_s_bytes(tmp_path, capsys, gap_in):
    path, owner = tmp_path / "geometry.json", tmp_path / "owner.json"
    flags = ["--speaker-height-m", "0.84", "--mic-height-in", "20", "--distance-m", "1.2", "--ceiling-height-m", "2.4",
             "--cabinet-back-wall-in", str(gap_in), "--cabinet-depth-mm", "300", "--toe-in-degrees", "0",
             "--side-wall-m", "1.4", "--cabinet-width-mm", "220", "--cabinet-height-in", "16"]

    code, stored = _run(["geometry", "set", *flags, "--path", str(path)], capsys)
    assert code == _refusal.EXIT_OK
    code, shown = _run(["geometry", "show", "--path", str(path)], capsys)

    assert code == _refusal.EXIT_OK
    expected = DeclaredGeometry(speaker_height_m=0.84, mic_height_m=20 * 0.0254, distance_m=1.2, ceiling_height_m=2.4,
                                cabinet_back_wall_m=gap_in * 0.0254, cabinet_depth_m=300 * 0.001, toe_in_degrees=0.0,
                                side_wall_m=1.4, cabinet_width_m=220 * 0.001, cabinet_height_m=16 * 0.0254)
    expected.save(owner)
    assert path.read_bytes() == owner.read_bytes()
    assert stored["declared"] == shown["declared"] == expected.to_dict()
    assert shown["derived_at_declared_distance"] == expected.facts()["derived_at_declared_distance"]
    assert set(shown["derived_at_declared_distance"]) == {"first_bounce_ms", "entanglement_floor_hz", "not_counted",
                                                          "front_panel_to_wall_m"}


@pytest.mark.parametrize("flags", [
    ["--speaker-height-m", "0.84", "--speaker-height-in", "33", "--mic-height-m", "0.84", "--distance-m", "1.0"],
    ["--speaker-height-m", "0.84", "--mic-height-m", "0.84", "--distance-m", "1.0",
     "--cabinet-back-wall-mm", "203.2", "--cabinet-back-wall-in", "8"],
    [],
])
def test_geometry_set_takes_a_field_and_exactly_one_unit_for_each(tmp_path, capsys, flags):
    path = tmp_path / "geometry.json"
    with pytest.raises(SystemExit) as usage:
        tune.main(["setup", "geometry", "set", *flags, "--path", str(path)])
    assert (usage.value.code, json.loads(capsys.readouterr().out)["code"]) == (_refusal.EXIT_UNREADABLE, "usage")
    assert not path.exists()


@pytest.mark.parametrize("stored, flags, expected", [
    # A readable file keeps every field that the call does not name.
    ({"speaker_height_m": 0.8, "mic_height_m": 0.9, "distance_m": 1.0, "cabinet_depth_m": 0.2, "side_wall_m": 1.4},
     ["--cabinet-depth-mm", "250"],
     {"speaker_height_m": 0.8, "mic_height_m": 0.9, "distance_m": 1.0, "cabinet_depth_m": 0.25, "side_wall_m": 1.4}),
    # A cabinet needs no placement (ADR-0509).
    (None, ["--cabinet-depth-mm", "250"], {"cabinet_depth_m": 0.25}),
    ({"cabinet_width_m": 0.2}, ["--cabinet-depth-mm", "250"], {"cabinet_width_m": 0.2, "cabinet_depth_m": 0.25}),
    # An unreadable file is repaired by a whole new declaration (ADR-0388).
    ({"front_wall_m": 1.0, "side_wall_m": 1.4}, _GEOMETRY,
     {"speaker_height_m": 0.84, "mic_height_m": 0.5, "distance_m": 1.2}),
    ({"front_wall_m": 1.0, "side_wall_m": 1.4}, ["--cabinet-depth-mm", "250"], None),
])
def test_geometry_set_keeps_the_stored_fields_it_is_not_given(tmp_path, capsys, stored, flags, expected):
    path = tmp_path / "geometry.json"
    if stored is not None:
        path.write_text(json.dumps(stored))
    if expected is None:
        with pytest.raises(SystemExit) as usage:
            tune.main(["setup", "geometry", "set", *flags, "--path", str(path)])
        assert (usage.value.code, json.loads(capsys.readouterr().out)["code"]) == (_refusal.EXIT_UNREADABLE, "usage")
        assert json.loads(path.read_text()) == stored
    else:
        code, answer = _run(["geometry", "set", *flags, "--path", str(path)], capsys)
        assert (code, answer["declared"]) == (_refusal.EXIT_OK, expected)
        assert DeclaredGeometry.load(path).to_dict() == expected


def test_geometry_set_refuses_an_out_of_range_field_by_name(tmp_path, capsys):
    path = tmp_path / "geometry.json"
    code, answer = _run(["geometry", "set", "--speaker-height-m", "0.84", "--mic-height-m", "0.84",
                         "--distance-m", "5.0", "--path", str(path)], capsys)
    assert (code, answer["code"], answer["evidence"]["field"]) == (
        _refusal.EXIT_REFUSED, "declared_geometry_invalid", "distance_m")
    assert not path.exists()


@pytest.mark.parametrize(("content", "code", "reason"), [
    (None, _refusal.EXIT_REFUSED, "declared_geometry_absent"),
    ('{"speaker_height_m": 0.9, "mic_height_m": 0.9, "distance_m": 1.0, "front_wall_m": 1.0}',
     _refusal.EXIT_UNREADABLE, "declared_geometry_unreadable"),
])
def test_missing_geometry_names_the_set_call_and_what_the_person_measures(tmp_path, capsys, content, code, reason):
    path = tmp_path / "geometry.json"
    if content is not None:
        path.write_text(content)
    exit_code, answer = _run(["geometry", "show", "--path", str(path)], capsys)
    assert (exit_code, answer["code"]) == (code, reason)
    (entry,) = answer["next"]
    assert shlex.split(entry["call"])[2:5] == ["setup", "geometry", "set"] and entry["person"]
    _parses(entry["call"])


def test_fetch_stores_the_vendor_calibration_and_remembers_the_mic(store, monkeypatch, capsys):
    """The vendor lookup is the seam; everything downstream of it is real."""

    def fake_fetch(*, model_key, serial, orientation, root, opener=None):
        return calibration.store_calibration(
            sign_convention="correction", text=SAMPLE_CAL, provider="dayton_audio", model=model_key,
            label="Dayton Audio iMM-6 / iMM-6C", source="https://vendor.example/cal.txt", serial=serial,
            orientation=orientation, root=root)

    monkeypatch.setattr(_vendor_calibration, "fetch_vendor_calibration", fake_fetch)

    code, answer = _run(["mic", "fetch", "--model", "dayton_imm6", "--serial", "700-1234", "--orientation", "0deg"],
                        capsys)

    assert code == _refusal.EXIT_OK
    assert (answer["calibration"]["provider"], answer["calibration"]["point_count"]) == ("dayton_audio", 3)
    stored = read_household_mic(path=store)
    assert stored is not None and stored.model_key == "dayton_imm6"
    assert stored.serial_display == "1234"  # last 4 only; the raw serial never lands
    assert answer["household_mic"] == stored.to_dict()


@pytest.mark.parametrize(("error", "code", "reason"), [
    (_vendor_calibration.CalibrationNotFoundError, _refusal.EXIT_REFUSED, mic_calibration.REFUSE_VENDOR_NOT_FOUND),
    (_vendor_calibration.CalibrationUpstreamError, _refusal.EXIT_REFUSED, mic_calibration.REFUSE_VENDOR_UNREACHABLE),
    # Past the argument check, a ValueError is the vendor's own file failing to parse.
    (ValueError, _refusal.EXIT_UNREADABLE, mic_calibration.REASON_FILE_UNREADABLE),
])
def test_a_failed_vendor_lookup_refuses_by_name_and_names_the_upload(store, monkeypatch, capsys, error, code, reason):
    def fake_fetch(**_kwargs):
        raise error("the vendor said no")

    monkeypatch.setattr(_vendor_calibration, "fetch_vendor_calibration", fake_fetch)

    exit_code, answer = _run(["mic", "fetch", "--model", "dayton_imm6", "--serial", "700-1234"], capsys)

    assert (exit_code, answer["code"], answer["status"]) == (code, reason, _refusal.STATUS_BY_CODE[code])
    assert shlex.split(answer["next"][0]["call"])[2:5] == ["setup", "mic", "upload"] and answer["next"][0]["person"]
    assert not store.exists()


@pytest.mark.parametrize("argv", [
    ["fetch", "--model", "no-such-mic", "--serial", "700-1234"],
    ["fetch", "--model", "dayton_imm6", "--serial", "  "],
    ["fetch", "--model", "minidsp_umik2", "--serial", "abc"],
])
def test_an_impossible_lookup_refuses_before_the_vendor_is_reached(store, monkeypatch, capsys, argv):
    def never(**_kwargs):  # pragma: no cover - the point is that it is not called
        raise AssertionError("the fetcher was reached")

    monkeypatch.setattr(_vendor_calibration, "fetch_vendor_calibration", never)

    code, answer = _run(["mic", *argv], capsys)

    assert (code, answer["code"]) == (_refusal.EXIT_REFUSED, mic_calibration.REFUSE_LOOKUP_INVALID)
    assert shlex.split(answer["next"][0]["call"])[2:] == ["setup", "mic", "models"]
    assert not store.exists()


DAYTON_TOOL = "https://support.daytonaudio.com/MicrophoneCalibrationTool"


class _Endless(io.RawIOBase):
    """An answer that never ends, so it is only ever read up to a bound."""

    def read(self, size=-1):
        if size is None or size < 0:
            raise AssertionError("the whole answer was read")
        return (SAMPLE_CAL.encode() * (size // len(SAMPLE_CAL) + 1))[:size]


class _CutOff(io.BytesIO):
    """A body that ends before its declared length: short, bytes still owed."""

    length = 1000


@pytest.mark.parametrize(("answer", "code", "reason"), [
    pytest.param(_Endless, _refusal.EXIT_UNREADABLE, mic_calibration.REASON_FILE_UNREADABLE, id="past-the-upload-cap"),
    pytest.param(lambda: _CutOff(SAMPLE_CAL.encode()), _refusal.EXIT_REFUSED,
                 mic_calibration.REFUSE_VENDOR_UNREACHABLE, id="cut-off-body"),
    pytest.param(lambda: io.BytesIO(b'<html><a href="https://127.0.0.1/cal.txt">file</a></html>'),
                 _refusal.EXIT_REFUSED, mic_calibration.REFUSE_VENDOR_LINK_OFF_HOST, id="loopback-link"),
    pytest.param(lambda: io.BytesIO(b'<a href="http://support.daytonaudio.com/files/cal.txt">file</a>'),
                 _refusal.EXIT_REFUSED, mic_calibration.REFUSE_VENDOR_LINK_OFF_HOST, id="cleartext-link"),
    pytest.param(lambda: io.BytesIO(b'<a href="file:///etc/passwd.txt">file</a>'),
                 _refusal.EXIT_REFUSED, mic_calibration.REFUSE_VENDOR_LINK_OFF_HOST, id="local-file-link"),
    pytest.param(lambda: io.BytesIO(b"<html><style>@keyframes pulse {\n50% { opacity: .5 }\n"
                                    b"100% { opacity: 1 }\n}</style></html>"),
                 _refusal.EXIT_REFUSED, mic_calibration.REFUSE_VENDOR_UNREACHABLE, id="markup-with-numeric-lines"),
])
def test_a_hostile_vendor_answer_refuses_by_name_and_reaches_nothing_else(
    store, tmp_path, monkeypatch, capsys, answer, code, reason,
):
    """The real fetch path against a faked network: what the lookup form answers is refused by name, no other
    address is requested, and nothing is filed. Any other request would be answered with a good calibration."""
    requested: list[str] = []

    def open_(req, timeout=None):
        url = req if isinstance(req, str) else req.full_url
        requested.append(url)
        return answer() if url == DAYTON_TOOL else io.BytesIO(SAMPLE_CAL.encode())

    monkeypatch.setattr(_vendor_calibration._OPENER, "open", open_)

    exit_code, document = _run(["mic", "fetch", "--model", "dayton_imm6", "--serial", "700-1234"], capsys)

    assert (exit_code, document["code"]) == (code, reason)
    assert requested == [DAYTON_TOOL]
    assert not store.exists()
    assert not any((tmp_path / "cal").rglob("*.json"))


def test_upload_stores_a_local_file_and_remembers_the_mic(store, tmp_path, capsys):
    path = tmp_path / "lab.txt"
    path.write_text(SAMPLE_CAL)

    code, answer = _run(["mic", "upload", str(path), "--label", "Lab mic"], capsys)

    assert code == _refusal.EXIT_OK
    assert answer["calibration"]["provider"] == "manual_upload"
    # A measurement-mic file states the mic's RESPONSE unless told otherwise.
    assert answer["calibration"]["sign_convention"] == "response"
    stored = read_household_mic(path=store)
    assert stored is not None and stored.label == "Lab mic"
    assert stored.serial_display is None  # an upload need carry no serial


@pytest.mark.parametrize("content", ["this is not a calibration file", None])
def test_an_unreadable_or_oversized_upload_is_refused(store, tmp_path, capsys, content):
    """The oversized file's head is a valid curve, so only the cap can refuse it."""
    path = tmp_path / "upload.txt"
    path.write_text(content or SAMPLE_CAL)
    if content is None:
        os.truncate(path, mic_calibration.MAX_UPLOAD_BYTES + 1)

    code, answer = _run(["mic", "upload", str(path)], capsys)

    assert (code, answer["code"]) == (_refusal.EXIT_UNREADABLE, mic_calibration.REASON_FILE_UNREADABLE)
    assert not store.exists()


def test_an_upload_that_cannot_be_filed_is_unwritable_not_unreadable(store, tmp_path, monkeypatch, capsys):
    """The Pi's calibration root is root-owned; a non-directory in its place reaches the same refusal as any user."""
    blocked = tmp_path / "not-a-directory"
    blocked.write_text("")
    monkeypatch.setenv("JASPER_CORRECTION_CALIBRATION_DIR", str(blocked))
    path = tmp_path / "lab.txt"
    path.write_text(SAMPLE_CAL)

    code, answer = _run(["mic", "upload", str(path)], capsys)

    assert (code, answer["code"], answer["status"]) == (
        _refusal.EXIT_WRITE_FAILED, mic_calibration.REASON_STORE_UNWRITABLE, "unwritable")
    assert not store.exists()


def test_show_prints_the_record_and_its_resolved_calibration(store, tmp_path, capsys):
    _upload(tmp_path, capsys)

    code, answer = _run(["mic", "show"], capsys)

    stored = read_household_mic(path=store)
    assert code == _refusal.EXIT_OK and stored is not None
    assert answer["household_mic"] == stored.to_dict()
    assert answer["calibration"]["calibration_id"] == stored.calibration_id
    assert answer["subject"]["record_path"] == str(store)


@pytest.mark.skipif(os.geteuid() == 0, reason="root reads a mode-000 file")
def test_show_refuses_a_record_this_user_cannot_read(store, tmp_path, capsys):
    """A record a non-root run cannot read is not "no mic registered"."""
    _upload(tmp_path, capsys)
    store.chmod(0)
    try:
        code, answer = _run(["mic", "show"], capsys)
    finally:
        store.chmod(0o644)

    assert (code, answer["code"], answer["evidence"]) == (
        _refusal.EXIT_REFUSED, "local_state_unreadable", {"path": str(store)})


def test_show_separates_no_record_from_a_record_whose_calibration_is_gone(store, tmp_path, capsys):
    """Two states the person acts on alike: register the microphone, so both name the models call and what to give."""
    code, answer = _run(["mic", "show"], capsys)
    assert (code, answer["code"]) == (_refusal.EXIT_REFUSED, mic_calibration.REFUSE_NONE_REGISTERED)
    assert shlex.split(answer["next"][0]["call"])[2:] == ["setup", "mic", "models"] and answer["next"][0]["person"]

    _upload(tmp_path, capsys)
    for stale in (tmp_path / "cal").rglob("*.json"):
        stale.unlink()
    code, answer = _run(["mic", "show"], capsys)

    assert (code, answer["code"]) == (_refusal.EXIT_REFUSED, mic_calibration.REFUSE_UNRESOLVABLE)
    assert answer["evidence"]["record_path"] == str(store)


def test_profile_reports_what_save_to_speaker_applies_and_posts_nothing(monkeypatch, capsys):
    opener = _profile_opener(monkeypatch, json.dumps(_PROFILE))

    code, answer = _run(["profile", "--hostname", "jts3.local"], capsys)

    assert code == _refusal.EXIT_OK
    assert (answer["candidate_fingerprint"], answer["profile_status"], answer["structure_and_trim_only"]) == (
        _FINGERPRINT, "ready_to_apply", True)
    assert answer["trims"]["tweeter"] == {"gain_db": -4.5, "delay_ms": 0.35, "inverted": True}
    assert [issue["code"] for issue in answer["issues"]] == ["driver_gain_derived_from_sensitivity"]
    assert [(request.full_url, request.data, request.get_header("Host")) for request in opener.requests] == [
        ("http://127.0.0.1" + basic_profile.REVIEW_PATH, None, "jts3.local")]


def test_a_profile_door_that_does_not_answer_is_not_a_traceback(monkeypatch, capsys):
    _profile_opener(monkeypatch, "<html>the wizard is starting")

    code, answer = _run(["profile"], capsys)

    assert (code, answer["code"], answer["evidence"]["path"]) == (
        _refusal.EXIT_UNREADABLE, wizard_client.REASON_ANSWER_LOST, basic_profile.REVIEW_PATH)


@pytest.mark.parametrize("code", ["measure_spl_calibration_required", "declared_geometry_unreadable"])
def test_a_setup_code_names_its_setup_call_whatever_the_caller_offered(code, capsys):
    """A run refused for missing setup names the setup call and what the person gives, not a retry of the run."""
    with _refusal.tune_answers():
        _refusal.failed(_refusal.EXIT_REFUSED, code, "a sentence", code=code, next_call=((TUNE, "plan"), "again"))
    (entry,) = json.loads(capsys.readouterr().out)["next"]
    assert shlex.split(entry["call"])[2] == "setup" and entry["person"]
    _parses(entry["call"])
