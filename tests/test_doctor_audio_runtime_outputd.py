# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

import json

import pytest

from jasper.cli.doctor import audio_runtime_outputd
from jasper.fanin.coupling import (
    DEFAULT_OUTPUTD_ACTIVE_RING_PATH,
)

from ._doctor_audio_runtime_fixtures import (
    _outputd_status_payload,
    _patch_status_reader,
    _seed_units,
)
from .test_doctor_audio_runtime_fanin import _patch_unreachable_status

def _patch_ring_coupled_box(
    monkeypatch,
    tmp_path,
    *,
    active_endpoint: bool = False,
    active_channels: int | None = None,
):
    """``active_endpoint`` adds the reconciler's marker, which selects the
    active-ring transport."""
    env_lines = []
    if active_channels is not None:
        env_lines.append(f"JASPER_OUTPUTD_ACTIVE_CHANNELS={active_channels}")
    if active_endpoint:
        # The marker and its ring path travel together: outputd refuses the crossed
        # pair at startup.
        env_lines.append("JASPER_OUTPUTD_RING_ACTIVE_ENDPOINT=1")
        env_lines.append(
            f"JASPER_OUTPUTD_SHM_RING_PATH={DEFAULT_OUTPUTD_ACTIVE_RING_PATH}"
        )
    env_path = tmp_path / "outputd.env"
    env_path.write_text("\n".join(env_lines) + "\n", encoding="utf-8")
    monkeypatch.setenv("JASPER_OUTPUTD_ENV_FILE", str(env_path))


def test_the_doctor_reads_outputd_env_through_the_units_own_layering(
    monkeypatch, tmp_path
):
    """The last EnvironmentFile wins, as it does for outputd itself."""
    from jasper.fanin.coupling import DAC_CONTENT_LANE_ENV

    base = tmp_path / "outputd.env"
    base.write_text(f"{DAC_CONTENT_LANE_ENV}=0\n", encoding="utf-8")
    grouping = tmp_path / "grouping-outputd.env"
    grouping.write_text(f"{DAC_CONTENT_LANE_ENV}=1\n", encoding="utf-8")
    monkeypatch.setenv("JASPER_OUTPUTD_ENV_FILE", str(base))
    monkeypatch.setattr(
        "jasper.platform.env_load.OUTPUTD_GROUPING_ENV_FILE", str(grouping)
    )

    env = audio_runtime_outputd.outputd_reconciled_env()

    assert env[DAC_CONTENT_LANE_ENV] == "1"


def test_outputd_content_bridge_detail_reports_every_mode():
    from jasper.cli.doctor.audio_runtime_outputd import _outputd_content_bridge_detail

    assert (
        _outputd_content_bridge_detail({"content_bridge": {"mode": "dac_content_ring"}})
        == "content_bridge=dac_content_ring"
    )
    assert (
        _outputd_content_bridge_detail({"content_bridge": {"mode": "shm_ring"}})
        == "content_bridge=shm_ring"
    )
    for malformed in ({}, {"content_bridge": None}, {"content_bridge": {}},
                      {"content_bridge": {"mode": ""}}):
        assert _outputd_content_bridge_detail(malformed) == "content_bridge=missing", malformed


def _outputd_aec_clock_payload(
    *,
    chip_ref_pcm: str | None = "plughw:CARD=Array,DEV=0",
    aec_clock: dict | None = None,
    chip_ref_active: bool = True,
) -> bytes:
    payload = json.loads(_outputd_status_payload().decode())
    payload["reference_outputs"]["chip_ref_pcm"] = chip_ref_pcm
    if chip_ref_pcm is not None:
        payload["reference_outputs"]["chip_ref_writer"] = {
            "desired": True,
            "enabled": chip_ref_active,
            "active": chip_ref_active,
            "status": "active" if chip_ref_active else "degraded",
            "open_error_count": 1 if not chip_ref_active else 0,
            "retry_count": 3 if not chip_ref_active else 1,
        }
    if aec_clock is not None:
        payload["reference_outputs"]["aec_clock"] = aec_clock
    return json.dumps(payload).encode()


def _aec_clock_block(*, verdict: str, status: str, ppm) -> dict:
    return {
        "chip_ref_sro_ppm": ppm,
        "sro_estimator_status": status,
        "verdict": verdict,
        "verdict_reason": f"{verdict}/{status}",
        "latency": {
            "dac_presentation_ms": 21.3,
            "playback_queue_ms": 64.0,
            "chip_ref_queue_ms": 80.0,
        },
    }


@pytest.mark.parametrize(
    "aec_clock",
    [
        _aec_clock_block(verdict="coherent", status="locked", ppm=1.2),
        _aec_clock_block(verdict="compensable", status="locked", ppm=42.0),
        # The initial lock window: the estimator has too few samples yet.
        _aec_clock_block(verdict="fallback", status="observing", ppm=None),
    ],
)
def test_aec_clock_drift_ok_for_every_healthy_estimator_state(monkeypatch, aec_clock):
    _seed_units()
    _patch_status_reader(
        monkeypatch, _outputd_aec_clock_payload(aec_clock=aec_clock)
    )

    r = audio_runtime_outputd.check_aec_clock_drift()

    assert r.status == "ok"
    assert r.reason == ""


def test_aec_clock_drift_warns_when_untrusted(monkeypatch):
    _seed_units()
    _patch_status_reader(
        monkeypatch,
        _outputd_aec_clock_payload(
            aec_clock=_aec_clock_block(verdict="fallback", status="untrusted", ppm=None)
        ),
    )
    r = audio_runtime_outputd.check_aec_clock_drift()
    assert r.status == "warn"
    assert r.reason == audio_runtime_outputd.REASON_AEC_CLOCK_UNTRUSTED


def test_aec_clock_drift_warns_when_optional_chip_reference_is_unavailable(
    monkeypatch,
):
    _seed_units()
    _patch_status_reader(
        monkeypatch,
        _outputd_aec_clock_payload(
            chip_ref_active=False,
            aec_clock=_aec_clock_block(
                verdict="fallback", status="observing", ppm=None
            ),
        ),
    )

    r = audio_runtime_outputd.check_aec_clock_drift()

    assert r.status == "warn"
    assert r.reason == audio_runtime_outputd.REASON_AEC_CLOCK_CHIP_REF_UNAVAILABLE


def test_aec_clock_drift_stands_down_without_a_chip_reference(monkeypatch):
    _seed_units()
    _patch_status_reader(monkeypatch, _outputd_aec_clock_payload(chip_ref_pcm=None))
    r = audio_runtime_outputd.check_aec_clock_drift()
    assert r.status == "skipped"
    assert r.reason == audio_runtime_outputd.REASON_AEC_CLOCK_CHIP_REF_NOT_CONFIGURED


# The ring-wire branches of `_outputd_buffer_health`: the wire that outputd
# attached to, against the wire that this box's resolver answers. The two sources
# are independent, so a disagreement is a real shear and a `fail`.


def _outputd_ring_status(*, fmt="S16_LE", channels=2, period=128, slots=2):
    """An attached shm_ring outputd, as rust state.rs publishes it."""
    return {
        "content": {
            "source": "shm_ring",
            "buffer_frames": period,
            "ring": {
                "slots": slots,
                "slot_frames": period,
                "capacity_frames": slots * period,
            },
        },
        "shm_ring": {
            "enabled": True,
            "attached": True,
            "slots": slots,
            "format": fmt,
            "channels": channels,
            "occupancy": 1,
        },
    }


def _buffer_health(data):
    from jasper.fanin.coupling import COUPLING_SHM_RING

    return audio_runtime_outputd._outputd_buffer_health(
        data, data["content"], content_hop=COUPLING_SHM_RING
    )


def test_buffer_health_passes_when_the_attached_wire_matches():
    result = _buffer_health(_outputd_ring_status(fmt="S32_LE"))
    assert isinstance(result, str), result
    assert "shm_ring_wire=S32_LE/2ch" in result
    assert "shm_ring_attached=True" in result


@pytest.mark.parametrize(
    "status_kwargs, reason",
    [
        # The resolver's default is S32_LE.
        ({"fmt": "S16_LE"}, audio_runtime_outputd.REASON_OUTPUTD_RING_FORMAT_SHEAR),
        # The default format, to isolate the channels axis.
        (
            {"fmt": "S32_LE", "channels": 6},
            audio_runtime_outputd.REASON_OUTPUTD_RING_CHANNELS_SHEAR,
        ),
    ],
    ids=["format", "channels"],
)
def test_buffer_health_fails_on_an_attached_wire_the_box_does_not_declare(
    status_kwargs, reason
):
    result = _buffer_health(_outputd_ring_status(**status_kwargs))

    assert not isinstance(result, str), "a wire shear must be a CheckResult, not detail"
    assert result.status == "fail"
    assert result.reason == reason


def test_buffer_health_skips_the_wire_comparison_before_attach():
    """Before the attach outputd publishes its own declaration, which proves
    nothing about a ring that does not exist yet."""
    data = _outputd_ring_status(fmt="S32_LE", channels=6)
    data["shm_ring"]["attached"] = False
    result = _buffer_health(data)
    assert isinstance(result, str), result
    assert "shm_ring_attached=False" in result


def test_buffer_health_resolves_the_wire_with_the_boxs_topology(monkeypatch):
    """``ring_b_channels`` is the one per-topology axis of the wire. Resolved
    without the topology, the doctor contradicts the reconciler."""
    import jasper.route.ring_readiness as rh
    import jasper.fanin.coupling as fc
    import jasper.active_speaker.graph.ring_wire as ring_wire

    sentinel = object()
    monkeypatch.setattr(rh, "load_topology_for_wire", lambda: sentinel)
    seen: list[object] = []

    def _resolve(topology=None):
        seen.append(topology)
        return fc.RingWire(
            sample_format="S16_LE",
            ring_a_channels=2,
            ring_b_channels=6,
            period_frames=128,
        )

    monkeypatch.setattr(ring_wire, "resolve_ring_wire", _resolve)
    # 6 channels is a shear for the shipped resolver and a match for this one.
    result = _buffer_health(_outputd_ring_status(channels=6))
    assert seen == [sentinel], "the buffer-health wire must be topology-resolved"
    assert isinstance(result, str), result


def _xrun_section(rate_per_hour, last_xrun_age_ms, xrun_count=2):
    return {
        "xrun_count": xrun_count,
        "xrun_rate_per_hour": rate_per_hour,
        "last_xrun_age_ms": last_xrun_age_ms,
    }


def test_outputd_xrun_warning_none_when_no_recent_xrun():
    """``last_xrun_age_ms`` is null when there was never an xrun."""
    quiet = _xrun_section(rate_per_hour=0.0, last_xrun_age_ms=None)
    assert audio_runtime_outputd._outputd_xrun_rate_warning(quiet) is None


def test_outputd_xrun_warning_suppressed_for_stale_burst():
    """A cleared deploy-time burst is not a current problem."""
    stale = _xrun_section(
        rate_per_hour=50.0,
        last_xrun_age_ms=audio_runtime_outputd._OUTPUTD_XRUN_RECENT_AGE_MS + 1,
    )
    assert audio_runtime_outputd._outputd_xrun_rate_warning(stale) is None


@pytest.mark.parametrize("rate_per_hour,xrun_count", [
    (audio_runtime_outputd._OUTPUTD_XRUN_RATE_WARN_PER_HOUR - 0.1, 2),
    # One xrun 3 s after a restart reads as 142/h while uptime is short.
    (142.1, 1),
])
def test_outputd_xrun_warning_suppressed_for_recent_blip(rate_per_hour, xrun_count):
    blip = _xrun_section(rate_per_hour, last_xrun_age_ms=1000, xrun_count=xrun_count)
    assert audio_runtime_outputd._outputd_xrun_rate_warning(blip) is None


def test_outputd_xrun_warning_fires_on_recent_sustained_rate():
    hot = _xrun_section(
        rate_per_hour=audio_runtime_outputd._OUTPUTD_XRUN_RATE_WARN_PER_HOUR,
        last_xrun_age_ms=2000,
    )
    reason = audio_runtime_outputd._outputd_xrun_rate_warning(hot)
    assert reason is not None
    assert "dac" in reason
    assert "xrun_rate_per_hour" in reason
    assert "last_xrun_age_ms" in reason


def _transport_health(env: dict[str, str], *, content_source: str):
    """Returns a ``CheckResult`` on a refusal, else the helper's 4-tuple."""
    payload = json.loads(_outputd_status_payload(content_source=content_source))
    return audio_runtime_outputd._outputd_transport_health(
        payload,
        payload["content"],
        payload["dac"],
        outputd_env=env,
        active_channels=None,
    )


_LANE_ARMED = {"JASPER_OUTPUTD_DAC_CONTENT_LANE": "1"}


def test_a_marker_armed_member_expects_the_source_outputd_publishes():
    """The marker selects the return ring, so outputd publishes `dac_content_ring`."""
    from jasper.cli.doctor._shared import CheckResult

    assert not isinstance(
        _transport_health(_LANE_ARMED, content_source="dac_content_ring"), CheckResult
    )


def test_a_marker_armed_member_still_refuses_a_central_ring_source():
    """`shm_ring` under an armed marker means that the daemon runs an older env."""
    from jasper.cli.doctor._shared import CheckResult

    result = _transport_health(_LANE_ARMED, content_source="shm_ring")
    assert isinstance(result, CheckResult)
    assert result.status == "fail"


def test_an_unbonded_box_keeps_expecting_the_central_ring():
    from jasper.cli.doctor._shared import CheckResult

    assert not isinstance(
        _transport_health({}, content_source="shm_ring"), CheckResult
    )
    stale = _transport_health({}, content_source="dac_content_ring")
    assert isinstance(stale, CheckResult)
    assert stale.status == "fail"


_OUTPUTD_DAC_HW = "pcm.outputd_dac {\n    type hw\n    card DAC8\n    device 0\n}\n"
_OUTPUTD_DAC_NULL = "pcm.outputd_dac {\n    type null\n}\n"


@pytest.mark.parametrize(
    "backend,dac_pcm_env,conf,status,reason",
    [
        (
            "alsa",
            "outputd_dac",
            _OUTPUTD_DAC_NULL,
            "fail",
            audio_runtime_outputd.REASON_OUTPUTD_DAC_RENDERED_NULL,
        ),
        ("alsa", "outputd_dac", _OUTPUTD_DAC_HW, "ok", ""),
        (
            # No outputd.env yet (fresh install): the unit runs alsa.
            None,
            "outputd_dac",
            _OUTPUTD_DAC_NULL,
            "fail",
            audio_runtime_outputd.REASON_OUTPUTD_DAC_RENDERED_NULL,
        ),
        (
            "fake",
            "outputd_dac",
            _OUTPUTD_DAC_NULL,
            "skipped",
            audio_runtime_outputd.REASON_OUTPUTD_DAC_RENDER_NOT_OPENED,
        ),
        (
            "alsa",
            "outputd_dac",
            None,
            "skipped",
            audio_runtime_outputd.REASON_OUTPUTD_DAC_RENDER_UNRESOLVED,
        ),
        (
            # outputd opens another PCM, so /etc/asound.conf says nothing about it.
            "alsa",
            "hw:CARD=Other,DEV=0",
            _OUTPUTD_DAC_NULL,
            "skipped",
            audio_runtime_outputd.REASON_OUTPUTD_DAC_RENDER_NOT_OPENED,
        ),
    ],
    ids=[
        "null-under-alsa",
        "real-device",
        "backend-unset-is-alsa",
        "not-alsa",
        "conf-absent",
        "other-pcm-skip",
    ],
)
def test_outputd_dac_render_reads_the_rendered_alsa_config(
    monkeypatch, tmp_path, backend, dac_pcm_env, conf, status, reason
):
    """A null-rendered DAC PCM is invisible in outputd's STATUS (#4605)."""
    env_path = tmp_path / "outputd.env"
    lines = [f"JASPER_OUTPUTD_DAC_PCM={dac_pcm_env}"]
    if backend is not None:
        lines.insert(0, f"JASPER_OUTPUTD_BACKEND={backend}")
    env_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    monkeypatch.setenv("JASPER_OUTPUTD_ENV_FILE", str(env_path))
    asound = tmp_path / "asound.conf"
    if conf is not None:
        asound.write_text(conf, encoding="utf-8")
    monkeypatch.setattr(audio_runtime_outputd, "ASOUND_CONF_PATH", asound)

    r = audio_runtime_outputd.check_outputd_dac_render()

    assert (r.status, r.reason) == (status, reason), r.detail


def _case_disabled(monkeypatch, tmp_path):
    _seed_units(enabled="disabled")


def _case_status_unreachable(monkeypatch, tmp_path):
    _seed_units()
    _patch_unreachable_status(monkeypatch)


def _case_expected_status(monkeypatch, tmp_path):
    _seed_units()
    _patch_status_reader(monkeypatch, _outputd_status_payload())


def _case_shm_ring_content_source(monkeypatch, tmp_path):
    _seed_units()
    _patch_status_reader(
        monkeypatch,
        _outputd_status_payload(
            content_source="shm_ring", content_buffer_frames=1024, period_frames=1024
        ),
    )


def _case_daemon_lags_its_own_env(monkeypatch, tmp_path):
    _seed_units()
    _patch_status_reader(monkeypatch, _outputd_status_payload(content_source="dac_content_ring"))


def _case_single_alsa_active_lane(monkeypatch, tmp_path):
    _seed_units()
    _patch_status_reader(
        monkeypatch,
        _outputd_status_payload(dac_pcm=audio_runtime_outputd._OUTPUTD_EXPECTED_DAC_PCM),
    )
    _patch_ring_coupled_box(monkeypatch, tmp_path, active_endpoint=True, active_channels=2)


def _case_tts_ceiling(overrides):
    def _case(monkeypatch, tmp_path):
        _seed_units()
        payload = json.loads(_outputd_status_payload().decode())
        payload["tts"].update(overrides)
        _patch_status_reader(monkeypatch, json.dumps(payload).encode())

    return _case


def _case_fake_backend(monkeypatch, tmp_path):
    _seed_units()
    _patch_status_reader(monkeypatch, _outputd_status_payload(backend="fake"))


def _case_marker_armed_member_ok(monkeypatch, tmp_path):
    grouping_env = tmp_path / "grouping-outputd.env"
    grouping_env.write_text("JASPER_OUTPUTD_DAC_CONTENT_LANE=1\n", encoding="utf-8")
    monkeypatch.setattr("jasper.platform.env_load.OUTPUTD_GROUPING_ENV_FILE", str(grouping_env))
    _seed_units()
    _patch_status_reader(
        monkeypatch,
        _outputd_status_payload(
            content_source="dac_content_ring",
            content_buffer_frames=1024,
            period_frames=1024,
        ),
    )


_R = audio_runtime_outputd
_SILENT = {"speaker_silent": True}


@pytest.mark.parametrize(
    "setup, expected_status, expected_reason, extra",
    [
        pytest.param(_case_disabled, "fail", _R.REASON_OUTPUTD_UNIT_NOT_ENABLED, _SILENT, id="test_outputd_service_fails_when_disabled"),
        pytest.param(_case_status_unreachable, "fail", _R.REASON_OUTPUTD_STATUS_UNREACHABLE, None, id="test_outputd_service_fails_when_status_socket_unreachable"),
        pytest.param(_case_expected_status, "ok", "", None, id="test_outputd_service_ok_with_expected_status"),
        pytest.param(_case_shm_ring_content_source, "ok", "", None, id="test_outputd_service_ok_with_shm_ring_content_source"),
        pytest.param(_case_daemon_lags_its_own_env, "fail", _R.REASON_OUTPUTD_CONTENT_SOURCE_MISMATCH, None, id="test_outputd_service_fails_when_the_daemon_lags_its_own_env"),
        pytest.param(_case_single_alsa_active_lane, "ok", "", None, id="test_outputd_service_ok_with_single_alsa_active_lane"),
        pytest.param(_case_tts_ceiling({"connections_rejected": 3}), "ok", _R.REASON_OUTPUTD_TTS_CONNECTIONS_REJECTED, None, id="test_outputd_service_reports_tts_ceiling_counters_without_escalating[connections-rejected]"),
        pytest.param(_case_tts_ceiling({"frame_timeouts": 2}), "ok", _R.REASON_OUTPUTD_TTS_FRAME_TIMEOUTS, None, id="test_outputd_service_reports_tts_ceiling_counters_without_escalating[frame-timeouts]"),
        pytest.param(_case_fake_backend, "fail", _R.REASON_OUTPUTD_BACKEND_NOT_ALSA, None, id="test_outputd_service_fails_on_fake_backend"),
        pytest.param(_case_marker_armed_member_ok, "ok", "", None, id="test_outputd_service_ok_on_a_marker_armed_member"),
    ],
)
def test_outputd_service_status(
    monkeypatch, tmp_path, setup, expected_status, expected_reason, extra
):
    setup(monkeypatch, tmp_path)

    r = audio_runtime_outputd.check_outputd_service()

    assert r.status == expected_status
    assert r.reason == expected_reason
    extra = extra or {}
    if "speaker_silent" in extra:
        assert r.speaker_silent is extra["speaker_silent"]


def _without(*keys: str) -> dict:
    payload = json.loads(_outputd_status_payload().decode())
    for key in keys:
        payload.pop(key)
    return payload


@pytest.mark.parametrize(
    "payload, check, expected",
    [
        ({}, "check_outputd_service", ("fail", _R.REASON_OUTPUTD_STATUS_MALFORMED)),
        (_without("content"), "check_outputd_service", ("fail", _R.REASON_OUTPUTD_STATUS_MALFORMED)),
        (_without("dac"), "check_outputd_service", ("fail", _R.REASON_OUTPUTD_STATUS_MALFORMED)),
        (
            _without("reference_outputs", "watchdog", "tts", "content_bridge"),
            "check_outputd_service",
            ("ok", ""),
        ),
        ({}, "check_aec_clock_drift", ("skipped", _R.REASON_AEC_CLOCK_CHIP_REF_NOT_CONFIGURED)),
    ],
    ids=["empty", "no-content", "no-dac", "sparse", "aec-empty"],
)
def test_an_absent_status_block_is_a_named_result(monkeypatch, payload, check, expected):
    _seed_units()
    _patch_status_reader(monkeypatch, json.dumps(payload).encode())

    r = getattr(audio_runtime_outputd, check)()

    assert (r.status, r.reason) == expected
