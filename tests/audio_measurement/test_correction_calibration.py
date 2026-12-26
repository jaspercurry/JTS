# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

from __future__ import annotations

import http.server
import json
import re
import stat as stat_module
import threading
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import numpy as np
import pytest

from jasper.audio_measurement.mic import calibration
from jasper.audio_measurement.mic.identity import measurement_mic_usb_ids, mic_tier_for_model
from jasper.audio_measurement.mic.identity import MIC_TIERS
from jasper.cli import _vendor_calibration as vendor
from tests._log_events import event_fields


SAMPLE_CAL = """# freq correction phase
20 -2.0 0
100 0.5 12
1000 1.5 20
20000 -1.0 0
"""


def test_parse_calibration_text_accepts_common_curve_shape():
    """The correction is magnitude-only: a vendor phase column is read past."""
    curve = calibration.parse_calibration_text(SAMPLE_CAL, sign_convention="correction")
    assert curve.freqs_hz == [20.0, 100.0, 1000.0, 20000.0]
    assert curve.correction_db == [-2.0, 0.5, 1.5, -1.0]
    assert curve.to_dict() == {
        "freqs_hz": [20.0, 100.0, 1000.0, 20000.0],
        "correction_db": [-2.0, 0.5, 1.5, -1.0],
    }


def test_parse_calibration_text_can_invert_response_curve():
    curve = calibration.parse_calibration_text(
        "20 -2\n100 3\n",
        sign_convention="response",
    )
    assert curve.correction_db == [2.0, -3.0]


def test_a_stored_record_without_a_sign_does_not_load(tmp_path: Path):
    """A record that omits the sign must fail, not get one of the two signs."""
    record = calibration.store_calibration(
        text=SAMPLE_CAL, provider="manual_upload", model="other",
        source="uploaded:lab.txt", root=tmp_path, sign_convention="response",
    ).to_dict()
    del record["sign_convention"]
    with pytest.raises(KeyError):
        calibration.CalibrationRecord.from_dict(record)


def test_apply_calibration_curve_interpolates_on_measurement_grid():
    curve = calibration.parse_calibration_text("20 -2\n100 0\n1000 2\n", sign_convention="correction")
    freqs = np.array([20.0, 60.0, 100.0, 1000.0])
    mag = np.array([0.0, 0.0, 0.0, 0.0])
    corrected = calibration.apply_calibration_curve(freqs, mag, curve)
    assert corrected[0] == -2.0
    assert corrected[2] == 0.0
    assert corrected[3] == 2.0
    assert -2.0 < corrected[1] < 0.0


def test_apply_calibration_curve_interpolates_in_log_frequency():
    curve = calibration.parse_calibration_text("10 0\n1000 2\n", sign_convention="correction")
    freqs = np.array([100.0])
    corrected = calibration.apply_calibration_curve(
        freqs, np.array([0.0]), curve,
    )
    assert corrected[0] == pytest.approx(1.0)


def test_calibration_curve_from_dict_is_strict_persisted_boundary():
    valid = {
        "freqs_hz": [20, 1000.0],
        "correction_db": [-1, 2.0],
        # Unknown keys, such as a phase column, still load.
        "phase_deg": [0, 10.0],
        "future_metadata": "allowed",
    }
    assert calibration.CalibrationCurve.from_dict(valid).to_dict() == {
        "freqs_hz": [20.0, 1000.0],
        "correction_db": [-1.0, 2.0],
    }
    for payload in (
        {**valid, "freqs_hz": [20.0, 20.0]},
        {**valid, "freqs_hz": [20.0, -100.0]},
        {**valid, "freqs_hz": [20.0, float("nan")]},
        {**valid, "freqs_hz": [20.0, "1000"]},
        {**valid, "correction_db": [-1.0]},
        {**valid, "correction_db": [False, 1.0]},
    ):
        with pytest.raises(ValueError):
            calibration.CalibrationCurve.from_dict(payload)


def test_store_load_roundtrip_redacts_serial_from_public_metadata(tmp_path: Path):
    record = calibration.store_calibration(
        sign_convention="correction",
        text=SAMPLE_CAL,
        provider="manual_upload",
        model="other",
        label="Lab mic",
        source="uploaded:lab.txt",
        serial="SECRET-123",
        root=tmp_path,
    )
    loaded = calibration.load_calibration_record(
        record.calibration_id,
        root=tmp_path,
    )
    assert loaded.calibration_id == record.calibration_id
    assert loaded.curve.freqs_hz == record.curve.freqs_hz
    public = loaded.public_metadata()
    assert public["serial_hash"]
    assert public["source"] == "uploaded_file"
    assert "SECRET" not in str(public)
    assert Path(loaded.raw_path).exists()
    assert Path(loaded.metadata_path).exists()


def test_stored_calibration_files_are_readable_by_the_registry_roots_group(
    tmp_path: Path,
):
    """`jts-tune setup mic` writes under sudo. A root-owned 0600 file is unreadable
    to the daemons, and the resolvers skip what they cannot read, so the take would
    measure uncalibrated with no trace."""
    record = calibration.store_calibration(
        sign_convention="correction",
        text=SAMPLE_CAL,
        provider="manual_upload",
        model="other",
        label="Lab mic",
        source="uploaded:lab.txt",
        root=tmp_path,
    )

    for path in (Path(record.raw_path), Path(record.metadata_path)):
        assert stat_module.S_IMODE(path.stat().st_mode) == 0o640
        assert path.stat().st_gid == path.parent.stat().st_gid


def test_load_calibration_record_rejects_corrupt_persisted_curve(tmp_path: Path):
    record = calibration.store_calibration(
        sign_convention="correction",
        text=SAMPLE_CAL,
        provider="manual_upload",
        model="other",
        label="Lab mic",
        source="uploaded:lab.txt",
        root=tmp_path,
    )
    metadata_path = Path(record.metadata_path)
    payload = json.loads(metadata_path.read_text())
    payload["curve"]["freqs_hz"][1] = "100"
    metadata_path.write_text(json.dumps(payload))

    with pytest.raises(ValueError, match="finite numbers"):
        calibration.load_calibration_record(record.calibration_id, root=tmp_path)


def test_dayton_fetch_posts_form_and_follows_calibration_link():
    calls: list[urllib.request.Request | str] = []

    def fake_open(req, timeout):
        calls.append(req)
        if isinstance(req, urllib.request.Request):
            data = urllib.parse.parse_qs(req.data.decode())
            assert data["Microphone"] == ["UMM-6"]
            assert data["SerialNumber"] == ["ABC123"]
            return b'<html><a href="/files/umm6_abc123.txt">cal</a></html>'
        assert req == "https://support.daytonaudio.com/files/umm6_abc123.txt"
        return b"20 -1\n100 0\n1000 1\n"

    text, source = vendor.fetch_dayton_calibration_text(
        vendor_model="UMM-6",
        serial="ABC123",
        opener=fake_open,
    )
    assert "1000 1" in text
    assert source.endswith("umm6_abc123.txt")
    assert len(calls) == 2


def test_dayton_fetch_follows_query_param_download_link():
    """Dayton's tool puts the calibration filename only in a query parameter, not in
    the URL path."""
    calls: list[urllib.request.Request | str] = []

    def fake_open(req, timeout):
        calls.append(req)
        if isinstance(req, urllib.request.Request):
            data = urllib.parse.parse_qs(req.data.decode())
            assert data["Microphone"] == ["iMM-6"]
            assert data["SerialNumber"] == ["cmm31555"]
            # The exact anchor shape of Dayton's live tool.
            return (
                b'<html><a href="/MicrophoneCalibrationTool/Download?'
                b"CalibrationFileName=cmm31555.txt&amp;"
                b"CalibrationFilePath=~%2Fcontent%2Fdata%2F"
                b"MicrophoneCalibrations%2FiMM-6%2Fcmm31555.txt&amp;"
                b"CalibrationFileReady=True&amp;Microphone=iMM-6&amp;"
                b'SerialNumber=cmm31555">cmm31555.txt</a></html>'
            )
        assert "CalibrationFileName=cmm31555.txt" in req
        return b"*1000Hz\t-38.2\n\n20.00\t-0.1\n1000\t0.0\n20000\t-2.5\n"

    text, source = vendor.fetch_dayton_calibration_text(
        vendor_model="iMM-6",
        serial="cmm31555",
        opener=fake_open,
    )
    assert "20.00" in text
    assert "Download" in source
    assert len(calls) == 2


def test_the_vendor_opener_refuses_a_redirect_off_its_own_https_host():
    """Followed only over https to the host that sent it; the target is never asked."""
    reached: list[str] = []

    class Redirecting(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802 - the stdlib's name
            if self.path == "/cal.txt":
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{self.server.server_port}/moved.txt")
                self.end_headers()
                return
            reached.append(self.path)
            body = b"20 -1\n100 0\n1000 1\n"
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    server = http.server.HTTPServer(("127.0.0.1", 0), Redirecting)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        with pytest.raises(vendor.CalibrationLinkRefused):
            vendor._default_urlopen(f"http://127.0.0.1:{server.server_port}/cal.txt", 5.0)
    finally:
        server.shutdown()
        server.server_close()
    assert reached == []


def test_minidsp_fetch_uses_serial_url_candidates():
    seen: list[str] = []

    def fake_open(req, timeout):
        assert isinstance(req, urllib.request.Request)
        seen.append(req.full_url)
        if req.full_url.endswith("/7001234.txt"):
            return b"20 -1\n100 0\n1000 1\n"
        raise OSError("not found")

    text, source = vendor.fetch_minidsp_calibration_text(
        vendor_model="umik-1",
        serial="700-1234",
        opener=fake_open,
    )
    assert "1000 1" in text
    assert source.endswith("/7001234.txt")
    assert seen[0] == "https://www.minidsp.com/images/umik/7001234.txt"


def test_minidsp_fetch_prefers_90deg_file_when_requested():
    seen: list[str] = []

    def fake_open(req, timeout):
        assert isinstance(req, urllib.request.Request)
        seen.append(req.full_url)
        if req.full_url.endswith("/7001234_90deg.txt"):
            return b"20 -1\n100 0\n1000 1\n"
        raise OSError("not found")

    _text, source = vendor.fetch_minidsp_calibration_text(
        vendor_model="umik-1",
        serial="700-1234",
        orientation="90deg",
        opener=fake_open,
    )
    assert source.endswith("/7001234_90deg.txt")
    assert seen[0].endswith("/7001234_90deg.txt")


def test_minidsp_requests_carry_a_non_default_user_agent():
    """miniDSP answers HTTP 403 to urllib's default Python-urllib/x.y User-Agent."""
    seen_headers: list[dict] = []

    def fake_open(req, timeout):
        assert isinstance(req, urllib.request.Request)
        seen_headers.append(dict(req.header_items()))
        if req.full_url.endswith("/7001234.txt"):
            return b"20 -1\n100 0\n1000 1\n"
        raise OSError("not found")

    vendor.fetch_minidsp_calibration_text(
        vendor_model="umik-1",
        serial="700-1234",
        opener=fake_open,
    )
    assert seen_headers
    for headers in seen_headers:
        ua = headers.get("User-agent", "")
        assert ua and "python-urllib" not in ua.lower()


def test_minidsp_umik2_candidates_try_scripts_endpoints_first():
    """Every /images/umik... candidate is a 404 for the UMIK-2."""
    urls = vendor._minidsp_candidate_urls(
        "umik-2", "810-1234", orientation="unknown",
    )
    assert urls == [
        "https://www.minidsp.com/scripts/umik2cal/umik.php/8101234.txt",
        "https://www.minidsp.com/scripts/umik2cal/umik90.php/8101234_90deg.txt",
        "https://www.minidsp.com/images/umik/8101234.txt",
        "https://www.minidsp.com/images/umik/8101234_90deg.txt",
    ]


def test_minidsp_umik2_candidates_respect_orientation_priority():
    urls = vendor._minidsp_candidate_urls(
        "umik-2", "810-1234", orientation="90deg",
    )
    assert urls[0] == (
        "https://www.minidsp.com/scripts/umik2cal/umik90.php/8101234_90deg.txt"
    )
    assert urls[1] == "https://www.minidsp.com/scripts/umik2cal/umik.php/8101234.txt"


def test_minidsp_umik2_fetch_uses_scripts_endpoint():
    seen: list[str] = []

    def fake_open(req, timeout):
        seen.append(req.full_url)
        if req.full_url == "https://www.minidsp.com/scripts/umik2cal/umik.php/8101234.txt":
            return b"20 -1\n100 0\n1000 1\n"
        raise urllib.error.HTTPError(req.full_url, 404, "not found", {}, None)

    text, source = vendor.fetch_minidsp_calibration_text(
        vendor_model="umik-2",
        serial="810-1234",
        opener=fake_open,
    )
    assert "1000 1" in text
    assert source == "https://www.minidsp.com/scripts/umik2cal/umik.php/8101234.txt"
    assert seen[0] == source


def test_minidsp_umik2_fetch_rejects_http_200_error_page():
    """For an unknown serial the scripts endpoints answer HTTP 200 with an HTML error
    page, never a 404."""
    seen: list[str] = []
    error_page = (
        b'<p style="color:red;">Unable to locate calibration data. Please '
        b'contact <a href="https://minidsp.desk.com">miniDSP support</a>.</p>'
    )

    def fake_open(req, timeout):
        seen.append(req.full_url)
        if "/scripts/umik2cal/" in req.full_url:
            return error_page
        raise urllib.error.HTTPError(req.full_url, 404, "not found", {}, None)

    with pytest.raises(vendor.CalibrationNotFoundError):
        vendor.fetch_minidsp_calibration_text(
            vendor_model="umik-2",
            serial="810-1234",
            opener=fake_open,
        )
    assert len(seen) == 4


def test_fetch_vendor_calibration_stores_known_mic_record(tmp_path: Path):
    def fake_open(req, timeout):
        return b"20 -1\n100 0\n1000 1\n"

    record = vendor.fetch_vendor_calibration(
        model_key="minidsp_umik1",
        serial="700-1234",
        root=tmp_path,
        opener=fake_open,
    )
    assert record.provider == "minidsp"
    assert record.model == "minidsp_umik1"
    assert record.source.endswith("/7001234.txt")
    public = record.public_metadata()
    assert public["source"] == "vendor_lookup"
    assert "7001234" not in str(public)
    assert record.serial_hash
    assert Path(record.raw_path).exists()
    # "7001234.txt" is the 0-degree file: stamped as served, not as hinted.
    assert record.orientation == "0deg"


def test_fetch_vendor_calibration_stamps_0deg_from_the_winning_url(tmp_path: Path):
    def fake_open(req, timeout):
        if req.full_url.endswith("/7001234.txt"):
            return b"20 -1\n100 0\n1000 1\n"
        raise urllib.error.HTTPError(req.full_url, 404, "not found", {}, None)

    record = vendor.fetch_vendor_calibration(
        model_key="minidsp_umik1", serial="700-1234", root=tmp_path, opener=fake_open,
    )
    assert record.source.endswith("/7001234.txt")
    assert record.orientation == "0deg"


def test_fetch_vendor_calibration_stamps_90deg_from_the_winning_url(tmp_path: Path):
    def fake_open(req, timeout):
        if req.full_url.endswith("_90deg.txt"):
            return b"20 -1\n100 0\n1000 1\n"
        raise urllib.error.HTTPError(req.full_url, 404, "not found", {}, None)

    record = vendor.fetch_vendor_calibration(
        model_key="minidsp_umik1", serial="700-1234", root=tmp_path, opener=fake_open,
    )
    assert record.source.endswith("_90deg.txt")
    assert record.orientation == "90deg"


def test_fetch_vendor_calibration_stamps_real_orientation_regardless_of_hint(
    tmp_path: Path,
):
    def fake_open(req, timeout):
        if req.full_url.endswith("_90deg.txt"):
            return b"20 -1\n100 0\n1000 1\n"
        raise urllib.error.HTTPError(req.full_url, 404, "not found", {}, None)

    record = vendor.fetch_vendor_calibration(
        model_key="minidsp_umik1",
        serial="700-1234",
        orientation="unknown",
        root=tmp_path,
        opener=fake_open,
    )
    assert record.orientation == "90deg"


def test_fetch_vendor_calibration_dayton_orientation_unaffected(tmp_path: Path):
    def fake_open(req, timeout):
        return b"20 -1\n100 0\n1000 1\n"

    record = vendor.fetch_vendor_calibration(
        model_key="dayton_imm6", serial="ABC123", root=tmp_path, opener=fake_open,
    )
    assert record.provider == "dayton_audio"
    assert record.orientation == "unknown"


def test_model_label_aliases_default_and_unknown():
    assert calibration.model_label_aliases("dayton_imm6") == ["iMM-6"]
    assert calibration.model_label_aliases("minidsp_umik2") == ["umik-2"]
    assert calibration.model_label_aliases("nope") == []  # no crash on unknown


def test_supported_models_every_entry_declares_usb_ids():
    for key, spec in calibration.SUPPORTED_MODELS.items():
        assert "usb_ids" in spec, key
        usb_ids = spec["usb_ids"]
        assert isinstance(usb_ids, tuple), key
        for usb_id in usb_ids:
            assert isinstance(usb_id, str), key
            # `vid:pid`, lower-case hex: how the kernel writes
            # /proc/asound/<card>/usbid, which bash compares against.
            assert re.fullmatch(r"[0-9a-f]{4}:[0-9a-f]{4}", usb_id), (key, usb_id)


def test_umik2_usb_id_is_the_measured_value():
    """Read from /proc/asound/UMIK2/usbid on a live unit."""
    assert calibration.SUPPORTED_MODELS["minidsp_umik2"]["usb_ids"] == (
        "2752:002b",
    )


def test_measurement_mic_usb_ids_collects_declared_ids_only():
    ids = measurement_mic_usb_ids()
    assert "2752:002b" in ids
    assert len(ids) == len(set(ids)), "ids must be de-duplicated"
    assert all(usb_id == usb_id.lower() for usb_id in ids)
    assert ids == ("2752:002b",)


def test_measurement_mic_usb_ids_never_collides_with_the_voice_array():
    """A registry that also matches the XVF3800 voice array would leave the speaker
    deaf."""
    from jasper.mics import xvf3800

    assert not set(measurement_mic_usb_ids()) & set(
        xvf3800.USB_VID_PIDS
    )


def test_mic_tier_for_model_known_reference_mics():
    assert mic_tier_for_model("minidsp_umik1") == "reference"
    assert mic_tier_for_model("minidsp_umik2") == "reference"


def test_mic_tier_for_model_known_consumer_mics():
    assert mic_tier_for_model("dayton_imm6") == "consumer"
    assert mic_tier_for_model("dayton_umm6") == "consumer"


def test_mic_tier_for_model_other_is_consumer():
    assert mic_tier_for_model("other") == "consumer"


def test_mic_tier_for_model_none_is_phone_the_most_conservative():
    assert mic_tier_for_model(None) == "phone"


def test_mic_tier_for_model_unknown_key_falls_back_to_consumer_not_a_crash():
    assert mic_tier_for_model("some_future_mic_not_yet_registered") == "consumer"


def test_supported_models_every_entry_declares_a_valid_tier():
    for key, spec in calibration.SUPPORTED_MODELS.items():
        assert spec.get("tier") in MIC_TIERS, key


def test_fetch_vendor_calibration_reuses_stored_record(tmp_path: Path):
    calls = {"n": 0}

    def fake_open(req, timeout):
        calls["n"] += 1
        if isinstance(req, urllib.request.Request):
            return (
                b'<html><a href="/MicrophoneCalibrationTool/Download?'
                b"CalibrationFileName=cmm31555.txt&amp;"
                b'CalibrationFilePath=~%2Fx%2Fcmm31555.txt">dl</a></html>'
            )
        return b"*1000Hz\t-38.2\n\n20.00\t-0.1\n1000\t0.0\n20000\t-2.5\n"

    r1 = vendor.fetch_vendor_calibration(
        model_key="dayton_imm6", serial="cmm31555", root=tmp_path, opener=fake_open,
    )
    after_first = calls["n"]
    assert after_first > 0  # first lookup hit the vendor
    r2 = vendor.fetch_vendor_calibration(
        model_key="dayton_imm6", serial="cmm31555", root=tmp_path, opener=fake_open,
    )
    assert calls["n"] == after_first
    assert r2.calibration_id == r1.calibration_id


@pytest.mark.parametrize(("provider", "model"), [
    ("minidsp", "minidsp_umik1"), ("minidsp", "minidsp_umik2"),
    ("dayton_audio", "dayton_imm6"), ("manual_upload", "minidsp_umik2"),
    ("minidsp", "other_mic"),
])
def test_find_stored_calibration_respects_orientation(tmp_path: Path, provider, model):
    calibration.store_calibration(
        sign_convention="correction",
        text="20 -1\n1000 0\n20000 1\n", provider=provider,
        model=model, source="vendor",
        serial="700-1234", orientation="0deg", root=tmp_path,
    )
    assert calibration.find_stored_calibration(
        provider=provider, model_key=model, serial="700-1234",
        orientation="0deg", root=tmp_path,
    ) is not None
    assert calibration.find_stored_calibration(
        provider=provider, model_key=model, serial="700-1234",
        orientation="90deg", root=tmp_path,
    ) is None
    compact = calibration.find_stored_calibration(
        provider=provider, model_key=model, serial="7001234", root=tmp_path,
    )
    assert (compact is not None) == (provider == "minidsp" and model.startswith("minidsp_umik"))


def test_find_stored_calibration_unknown_query_matches_any_stored_orientation(
    tmp_path: Path,
):
    """The phone flow never declares an orientation. If "unknown" missed a "0deg"
    record, every visit would fetch from the vendor again."""
    calibration.store_calibration(
        sign_convention="correction",
        text="20 -1\n1000 0\n20000 1\n", provider="minidsp",
        model="minidsp_umik1", label="UMIK-1", source="vendor",
        serial="7001234", orientation="0deg", root=tmp_path,
    )
    found = calibration.find_stored_calibration(
        provider="minidsp", model_key="minidsp_umik1", serial="7001234",
        orientation="unknown", root=tmp_path,
    )
    assert found is not None
    assert found.orientation == "0deg"


def test_fetch_vendor_calibration_cache_hit_survives_unknown_hint_across_calls(
    tmp_path: Path,
):
    call_count = 0

    def fake_open(req, timeout):
        nonlocal call_count
        call_count += 1
        if req.full_url.endswith("_90deg.txt"):
            return b"20 -1\n100 0\n1000 1\n"
        raise urllib.error.HTTPError(req.full_url, 404, "not found", {}, None)

    first = vendor.fetch_vendor_calibration(
        model_key="minidsp_umik1", serial="700-1234", root=tmp_path, opener=fake_open,
    )
    assert first.orientation == "90deg"
    assert call_count > 0
    calls_after_first_fetch = call_count

    def boom(req, timeout):
        raise AssertionError("must not re-fetch from the vendor on a cache hit")

    second = vendor.fetch_vendor_calibration(
        model_key="minidsp_umik1", serial="700-1234", root=tmp_path, opener=boom,
    )
    assert second.orientation == "90deg"
    assert second.calibration_id == first.calibration_id
    assert call_count == calls_after_first_fetch


# An upload has no serial, so `find_stored_calibration` cannot reach it.
# jasper.audio_measurement.mic.household finds it by content hash.
def test_find_stored_calibration_by_content_hash_resolves_upload_with_no_serial(
    tmp_path: Path,
):
    record = calibration.store_calibration(
        sign_convention="correction",
        text=SAMPLE_CAL,
        provider="manual_upload",
        model="other",
        label="Lab mic",
        source="uploaded:lab.txt",
        root=tmp_path,
    )
    assert record.serial_hash is None  # the upload path never has a serial

    found = calibration.find_stored_calibration_by_content_hash(
        file_sha256=record.file_sha256, root=tmp_path,
    )
    assert found is not None
    assert found.calibration_id == record.calibration_id


def test_find_stored_calibration_by_content_hash_also_resolves_vendor_records(
    tmp_path: Path,
):
    record = calibration.store_calibration(
        sign_convention="correction",
        text="20 -1\n1000 0\n20000 1\n", provider="minidsp",
        model="minidsp_umik1", label="UMIK-1", source="vendor",
        serial="7001234", orientation="0deg", root=tmp_path,
    )
    found = calibration.find_stored_calibration_by_content_hash(
        file_sha256=record.file_sha256, root=tmp_path,
    )
    assert found is not None
    assert found.calibration_id == record.calibration_id


def test_find_stored_calibration_by_content_hash_misses_are_none(tmp_path: Path):
    assert calibration.find_stored_calibration_by_content_hash(
        file_sha256="0" * 64, root=tmp_path,
    ) is None
    assert calibration.find_stored_calibration_by_content_hash(
        file_sha256="", root=tmp_path,
    ) is None


# Vendor files are RESPONSE curves.
# Stored as "correction", the mic's response would be ADDED to each measurement.
# Proof, for one UMIK-2: its 90-degree file is ~9.4 dB MORE negative at 20 kHz than
# its 0-degree file, and a mic is less sensitive off-axis at HF.

# The real miniDSP UMIK shape: a quoted header line, then tab-separated
# frequency/dB rows. The serial is synthetic: a serial identifies a household.
UMIK_0DEG_CAL = (
    '"Sens Factor =-12.07dB, AGain =18dB, SERNO: 7000000"\n'
    "10.054\t-6.6664\n"
    "100.000\t-0.3600\n"
    "1000.000\t-0.0200\n"
    "4000.000\t0.8900\n"
    "10000.000\t0.3000\n"
    "15000.000\t-1.0700\n"
    "20000.000\t-2.4500\n"
)
UMIK_0DEG_FILE_DB = [-6.6664, -0.36, -0.02, 0.89, 0.30, -1.07, -2.45]
UMIK_0DEG_CORRECTION_DB = [-db for db in UMIK_0DEG_FILE_DB]


def test_vendor_fetched_umik_is_stored_as_the_negated_response(tmp_path: Path):
    """`correction_db` is the NEGATION of the vendor file."""
    def fake_open(req, timeout):
        return UMIK_0DEG_CAL.encode("utf-8")

    record = vendor.fetch_vendor_calibration(
        model_key="minidsp_umik2", serial="000-0001", root=tmp_path,
        opener=fake_open,
    )

    assert record.sign_convention == "response"
    assert record.curve.correction_db == pytest.approx(UMIK_0DEG_CORRECTION_DB)
    # The mic is 2.45 dB DOWN at 20 kHz, so the correction ADDS 2.45 dB.
    assert record.curve.freqs_hz[-1] == 20000.0
    assert record.curve.correction_db[-1] == pytest.approx(2.45)
    assert Path(record.raw_path).read_text() == UMIK_0DEG_CAL


def test_vendor_fetched_dayton_is_also_stored_as_a_response_curve(tmp_path: Path):
    def fake_open(req, timeout):
        return b"20 -1\n1000 0\n20000 2\n"

    record = vendor.fetch_vendor_calibration(
        model_key="dayton_imm6", serial="ABC123", root=tmp_path,
        opener=fake_open,
    )
    assert record.provider == "dayton_audio"
    assert record.sign_convention == "response"
    assert record.curve.correction_db == pytest.approx([1.0, 0.0, -2.0])


def test_supported_models_declare_a_sign_convention():
    for key, spec in calibration.SUPPORTED_MODELS.items():
        assert spec.get("sign_convention") in ("correction", "response"), key


def test_no_repo_caller_leaves_the_calibration_sign_convention_implicit():
    """Nobody inherits the parser's bare default."""
    import ast

    repo = Path(__file__).resolve().parents[2]
    sources = sorted((repo / "jasper").rglob("*.py"))
    # Plus the test modules that read a REAL vendor calibration file. Invented
    # two-column fixtures make no claim about a real microphone's sign.
    sources += [
        repo / "tests" / "_flat_lin_corpus.py",
        repo / "tests" / "audio_measurement" / "test_audio_measurement_program_analysis.py",
    ]
    parsers = ("parse_calibration_text", "store_calibration")
    # function name -> why a bare call is allowed from it.
    sign_agnostic = {
        "_looks_like_calibration": "validity probe; discards the numbers",
    }

    offenders: list[str] = []
    for path in sources:
        text = path.read_text(encoding="utf-8")
        if not any(name in text for name in parsers):
            continue
        tree = ast.parse(text)
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if node.name in sign_agnostic:
                continue
            for call in ast.walk(node):
                if not isinstance(call, ast.Call):
                    continue
                func = call.func
                name = (
                    func.id if isinstance(func, ast.Name)
                    else func.attr if isinstance(func, ast.Attribute)
                    else ""
                )
                if name not in parsers:
                    continue
                if any(kw.arg == "sign_convention" for kw in call.keywords):
                    continue
                offenders.append(
                    f"{path.relative_to(repo)}:{call.lineno} in {node.name}()"
                )
    assert offenders == []


@pytest.mark.parametrize("find", [
    lambda record, root: calibration.find_stored_calibration(
        provider="minidsp", model_key="minidsp_umik1", serial="7001234", root=root,
    ),
    lambda record, root: calibration.find_stored_calibration_by_content_hash(
        file_sha256=record.file_sha256, root=root,
    ),
], ids=["by_serial", "by_content_hash"])
@pytest.mark.parametrize("corrupt_body, reason", [
    (lambda raw: "{", "JSONDecodeError"),
    (lambda raw: json.dumps({**raw, "curve": {
        **raw["curve"], "correction_db": [10**400, *raw["curve"]["correction_db"][1:]],
    }}), "ValueError"),
    (lambda raw: json.dumps({**raw, "fetched_at": 10**400}), "OverflowError"),
], ids=["truncated", "curve_point_past_float", "fetched_at_past_float"])
def test_a_corrupt_stored_record_is_journaled_and_skipped(
    tmp_path: Path, caplog, find, corrupt_body, reason,
):
    record = calibration.store_calibration(
        sign_convention="correction",
        text=SAMPLE_CAL, provider="minidsp", model="minidsp_umik1",
        source="vendor", serial="7001234", root=tmp_path,
    )
    raw = json.loads(Path(record.metadata_path).read_text(encoding="utf-8"))
    corrupt = Path(record.metadata_path).with_name("corrupt.json")
    corrupt.write_text(corrupt_body(raw), encoding="utf-8")

    with caplog.at_level("WARNING"):
        found = find(record, tmp_path)

    assert found is not None and found.calibration_id == record.calibration_id
    assert event_fields(caplog, "correction.calibration_record_unreadable") == {
        "path": str(corrupt), "reason": reason,
    }
