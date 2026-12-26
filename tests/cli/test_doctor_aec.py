# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

import json
from unittest.mock import patch

import pytest

from jasper.aec.bridge_telemetry import BRIDGE_STATS_SCHEMA_VERSION, BRIDGE_STATS_STALE_SEC
from jasper.chip_aec import health as chip_aec_health
from jasper.aec.audio_profile_state import MicProbe, RuntimeAecEnv
from jasper.cli.doctor import _evidence, aec
from jasper.mics import xvf3800
from jasper.voice.mic_presence import MicPresence

from tests.doctor_test_support import _stub_unit_active_states


# The monotonic clock that the bridge fixtures share with the doctor.
_NOW_MONOTONIC = 1_000.0
_ENDPOINT = "127.0.0.1:9891"

# A loud mic with no reference: the signature that the output check exists for.
_SILENT = (0, 2_500)
_HEALTHY = (1_200, 2_400)
_IDLE = (0, 200)


def _bridge_stats(
    windows=(),
    *,
    window_age_sec: float = 1.0,
    snapshot_age_sec: float = 0.5,
    process_age_sec: float = 60.0,
    frame_age_ms: int | None = 100,
    source: str = "outputd_udp",
    endpoint: str = _ENDPOINT,
    updated_epoch_sec: float = 50_000.0,
    schema_version: int | None = BRIDGE_STATS_SCHEMA_VERSION,
) -> dict:
    """One bridge snapshot; `windows` holds (ref, mic) RMS pairs."""
    return {
        "schema_version": schema_version,
        "updated_epoch_sec": updated_epoch_sec,
        "reference_input": {
            "source": source,
            "endpoint": endpoint,
            "frames_enqueued": 0 if frame_age_ms is None else 100,
            "last_frame_age_ms": frame_age_ms,
            "snapshot_monotonic_ms": (_NOW_MONOTONIC - snapshot_age_sec) * 1000,
            "process_age_ms": (process_age_sec - snapshot_age_sec) * 1000,
        },
        "rms": {"windows": [
            {"ref": ref, "mic": mic, "monotonic_ms": (_NOW_MONOTONIC - window_age_sec) * 1000}
            for ref, mic in windows
        ]},
    }


def _outputd_status(target: str | None = _ENDPOINT, active: bool = True) -> dict:
    return {"reference_outputs": {
        "udp_target": target, "udp_active": active, "udp_error_count": 3,
    }}


@pytest.fixture
def bridge_output_row(monkeypatch, tmp_path):
    """Run the output check on one bridge snapshot; `stats=None` stages no readable
    file. `reads` counts the reads of outputd's STATUS."""
    path = tmp_path / "aec_bridge_stats.json"
    monkeypatch.setenv("JASPER_AEC_BRIDGE_STATS_PATH", str(path))
    monkeypatch.setattr(aec.time, "monotonic", lambda: _NOW_MONOTONIC)
    monkeypatch.setattr(aec, "parked_follower_result", lambda _label: None)
    monkeypatch.setattr(
        aec, "run", lambda *_a, **_k: pytest.fail("the check must fork no subprocess"),
    )
    _stub_unit_active_states(monkeypatch, {"jasper-aec-bridge.service": "active"})

    def row(stats: dict | None, *, playing: bool = True, outputd=_outputd_status()):
        def outputd_status():
            row.reads += 1
            return _evidence.StatusRead(outputd, None if outputd else OSError("refused"))

        row.reads = 0
        path.write_text("not-json" if stats is None else json.dumps(stats), encoding="utf-8")
        monkeypatch.setattr(_evidence.evidence, "outputd_status", outputd_status)
        monkeypatch.setattr(aec, "_loopback_playback_active", lambda: playing)
        return aec.check_aec_bridge_output_health()

    return row


@pytest.mark.parametrize(
    "stats, playing, status, reason",
    [
        # An active bridge publishes a window every RMS_LOG_INTERVAL_SEC.
        (_bridge_stats(), True, "warn", aec.REASON_BRIDGE_OUTPUT_NO_WINDOWS),
        # The stats writer republishes an old window long after the loop wedged.
        (
            _bridge_stats([_HEALTHY], window_age_sec=92.0), True,
            "warn", aec.REASON_BRIDGE_OUTPUT_NO_WINDOWS,
        ),
        (_bridge_stats([_IDLE] * 10), True, "ok", aec.REASON_BRIDGE_OUTPUT_CHIP_ONLY),
        (_bridge_stats([_HEALTHY] * 8), True, "ok", aec.REASON_BRIDGE_OUTPUT_CHIP_ONLY),
        # The alarm starts at 5 silent-ref windows.
        (
            _bridge_stats([_HEALTHY] * 6 + [_SILENT] * 3), True,
            "ok", aec.REASON_BRIDGE_OUTPUT_CHIP_ONLY,
        ),
        (
            _bridge_stats([_SILENT] * 5), True,
            "fail", aec.REASON_BRIDGE_OUTPUT_REF_SILENT_UNCONFIRMED,
        ),
        # One healthy window proves the ref chain.
        (
            _bridge_stats([_SILENT] * 7 + [_HEALTHY]), True,
            "ok", aec.REASON_BRIDGE_OUTPUT_REF_PROVEN_HEALTHY,
        ),
        # With no renderer on the loopback a silent ref is expected.
        (
            _bridge_stats([_SILENT] * 5), False,
            "ok", aec.REASON_BRIDGE_OUTPUT_REF_SILENT_NO_MUSIC,
        ),
        # The wall clock steps; only the monotonic stamps count.
        (
            _bridge_stats([_SILENT] * 5, updated_epoch_sec=10**12), True,
            "fail", aec.REASON_BRIDGE_OUTPUT_REF_SILENT_UNCONFIRMED,
        ),
        (
            _bridge_stats([_HEALTHY] * 8, updated_epoch_sec=-(10**12)), True,
            "ok", aec.REASON_BRIDGE_OUTPUT_CHIP_ONLY,
        ),
        # A healthy RMS history never overrides a receiver that stopped.
        (
            _bridge_stats([_HEALTHY] * 8, frame_age_ms=8_000), False,
            "fail", aec.REASON_REF_RECEIVER_STALE,
        ),
        (
            _bridge_stats([_HEALTHY] * 8, frame_age_ms=None), True,
            "fail", aec.REASON_REF_ZERO_FRAMES_AFTER_GRACE,
        ),
        (
            _bridge_stats([_HEALTHY] * 8, source="alsa"), True,
            "fail", aec.REASON_REF_ROUTE_MISMATCH,
        ),
        (
            _bridge_stats([_HEALTHY] * 8, endpoint="127.0.0.1:9999"), True,
            "fail", aec.REASON_REF_ROUTE_MISMATCH,
        ),
        # A young bridge gets a grace, also over silent windows.
        (
            _bridge_stats([_SILENT] * 8, process_age_sec=9.9, frame_age_ms=None), True,
            "ok", aec.REASON_REF_STARTUP_GRACE,
        ),
        # The snapshot is still fresh, so the receiver is stale, not the writer.
        (
            _bridge_stats(
                snapshot_age_sec=BRIDGE_STATS_STALE_SEC - 0.5, frame_age_ms=1_000,
            ), True,
            "fail", aec.REASON_REF_RECEIVER_STALE,
        ),
        (
            _bridge_stats(
                snapshot_age_sec=BRIDGE_STATS_STALE_SEC + 0.5, frame_age_ms=1_000,
            ), True,
            "fail", aec.REASON_REF_STATS_WRITER_STALE,
        ),
        (
            _bridge_stats([_HEALTHY] * 8, snapshot_age_sec=-0.1), True,
            "fail", aec.REASON_REF_STATS_UNREADABLE,
        ),
        # No snapshot of the current schema is missing evidence.
        (None, False, "warn", aec.REASON_BRIDGE_OUTPUT_WINDOWS_UNREADABLE),
        (
            _bridge_stats(schema_version=BRIDGE_STATS_SCHEMA_VERSION - 1), False,
            "warn", aec.REASON_BRIDGE_OUTPUT_WINDOWS_UNREADABLE,
        ),
        (
            _bridge_stats(schema_version=None), False,
            "warn", aec.REASON_BRIDGE_OUTPUT_WINDOWS_UNREADABLE,
        ),
    ],
    ids=[
        "no-windows", "aged-out-windows", "idle", "healthy", "below-alarm", "silent-ref",
        "one-healthy-window", "loopback-closed", "clock-forward", "clock-backward",
        "receiver-stale", "zero-frames", "other-source", "other-endpoint",
        "startup-grace", "fresh-writer", "stale-writer", "future-snapshot",
        "no-snapshot", "other-schema", "no-schema",
    ],
)
def test_bridge_output_row(bridge_output_row, stats, playing, status, reason):
    result = bridge_output_row(stats, playing=playing)

    assert (result.status, result.reason) == (status, reason)
    # outputd's STATUS costs a socket read, and only a failing row needs it.
    assert bridge_output_row.reads == (status == "fail")
    assert bool(result.remedy) == (status == "fail")


def test_a_silent_reference_names_the_hop_that_outputd_reports(bridge_output_row):
    def row(outputd):
        result = bridge_output_row(_bridge_stats([_SILENT] * 8), outputd=outputd)
        assert result.status == "fail"
        return result

    sending = row(_outputd_status())
    inactive = row(_outputd_status(active=False))
    elsewhere = row(_outputd_status("127.0.0.1:9999"))
    switched_off = row(_outputd_status(None, active=False))
    unread = row(None)

    assert sending.reason == inactive.reason == aec.REASON_BRIDGE_OUTPUT_REF_SILENT_UNCONFIRMED
    assert elsewhere.reason == aec.REASON_BRIDGE_OUTPUT_REF_SILENT_ENDPOINT_MISMATCH
    assert switched_off.reason == unread.reason == (
        aec.REASON_BRIDGE_OUTPUT_REF_SILENT_TARGET_UNKNOWN
    )
    # A STATUS that could not be read is not a STATUS with no target.
    assert unread.detail != switched_off.detail
    # outputd is the hop to repair in each row but the one where it sends.
    assert sending.remedy != inactive.remedy
    assert inactive.remedy == elsewhere.remedy == switched_off.remedy == unread.remedy


def test_bridge_output_row_skips_when_the_bridge_is_down(monkeypatch):
    """A skip, not an ok: the row it defers to is check_aec_bridge_running."""
    monkeypatch.setattr(aec, "parked_follower_result", lambda _label: None)
    _stub_unit_active_states(monkeypatch, {})

    result = aec.check_aec_bridge_output_health()

    assert result.status == "skipped"
    assert result.reason == aec.REASON_BRIDGE_OUTPUT_BRIDGE_NOT_RUNNING


def test_loopback_playback_active_reads_proc_status(tmp_path):
    """/proc/asound status is the single word `closed`, or `state: RUNNING\\n…`."""
    fake_root = tmp_path / "asound" / "Loopback" / "pcm0p"
    fake_root.mkdir(parents=True)
    sub_paths = []
    for sub in range(4):
        d = fake_root / f"sub{sub}"
        d.mkdir()
        status = d / "status"
        status.write_text("closed\n")
        sub_paths.append(str(status))

    with patch("glob.glob", return_value=sub_paths):
        assert aec._loopback_playback_active() is False
        # The reader is cached per doctor run (ADR-0233 rule 4), so reset it to act as a
        # new run.
        _evidence.evidence.reset()
        (fake_root / "sub2" / "status").write_text(
            "state: RUNNING\nowner_pid   : 12345\n"
        )
        assert aec._loopback_playback_active() is True

    # No status files: snd-aloop is not loaded.
    _evidence.evidence.reset()
    with patch("glob.glob", return_value=[]):
        assert aec._loopback_playback_active() is False


def _alignment_env(status: str) -> RuntimeAecEnv:
    return RuntimeAecEnv(
        chip_enabled=True,
        chip_aec_alignment=chip_aec_health.AlignmentHealth(
            status=status,
            reason="published reason",
            action=chip_aec_health.ACTION_RECOMMISSION,
        ),
    )


@pytest.mark.parametrize(
    "status, expected_result, expected_reason",
    [
        (chip_aec_health.STATUS_READY, "ok", "REASON_ALIGNMENT_READY"),
        (
            chip_aec_health.STATUS_DISCLOSED_STALE, "warn",
            "REASON_ALIGNMENT_NOT_READY",
        ),
        (
            chip_aec_health.STATUS_CHECKING, "warn",
            "REASON_ALIGNMENT_NOT_READY",
        ),
        (
            chip_aec_health.STATUS_FAULT, "warn",
            "REASON_ALIGNMENT_NOT_READY",
        ),
        (
            chip_aec_health.STATUS_UNAVAILABLE, "warn",
            "REASON_ALIGNMENT_NOT_READY",
        ),
        ("", "ok", "REASON_ALIGNMENT_NO_VERDICT"),
    ],
)
def test_chip_aec_alignment_row_follows_the_published_record(
    status, expected_result, expected_reason,
):
    result = aec._assess_chip_aec_alignment(_alignment_env(status))

    assert result.name == "Chip-AEC alignment"
    assert result.status == expected_result
    assert result.reason == getattr(aec, expected_reason)


def test_aec_bridge_running_does_not_re_render_the_audio_profile(monkeypatch):
    """To render the profile status costs a mic-firmware probe; other rows own it."""

    def unexpected_status(**_kwargs):
        raise AssertionError("the running branch must not re-render /aec")

    monkeypatch.setattr(aec, "parked_follower_result", lambda _label: None)
    _stub_unit_active_states(monkeypatch, {"jasper-aec-bridge.service": "active"})
    monkeypatch.setattr(
        aec, "_audio_profile_status_for_doctor", unexpected_status,
    )

    result = aec.check_aec_bridge_running()

    assert result.status == "ok"
    assert result.reason == aec.REASON_BRIDGE_RUNNING


def test_aec_bridge_down_during_commissioning_is_intentional_not_a_failure(
    monkeypatch,
):
    """The commissioner stops the AEC stack for its audible run."""

    monkeypatch.setattr(aec, "parked_follower_result", lambda _label: None)
    _stub_unit_active_states(
        monkeypatch, {"jasper-aec-commission.service": "activating"},
    )

    result = aec.check_aec_bridge_running()

    assert result.status == "ok"
    assert result.reason == aec.REASON_BRIDGE_COMMISSIONING


def test_aec_bridge_down_separates_a_withheld_verdict_from_a_dead_bridge(
    monkeypatch, tmp_path
):
    """Without the ready marker systemd never runs the start job, so the reconciler
    is at fault, not the bridge (ADR-0224)."""
    marker = tmp_path / "aec-bridge-ready"
    monkeypatch.setenv("JASPER_AEC_BRIDGE_READY_MARKER", str(marker))
    monkeypatch.setattr(aec, "parked_follower_result", lambda _label: None)
    _stub_unit_active_states(monkeypatch, {})
    monkeypatch.setattr(xvf3800, "is_present", lambda: True)
    monkeypatch.setattr(
        xvf3800,
        "capture_channels",
        lambda: xvf3800.VARIANT_6CH.capture_channels,
    )

    withheld = aec.check_aec_bridge_running()
    marker.write_text("reason=systemd\n")
    admitted = aec.check_aec_bridge_running()

    assert withheld.status == "fail"
    assert admitted.status == "fail"
    assert withheld.reason == aec.REASON_BRIDGE_DOWN_READY_ABSENT
    assert admitted.reason == aec.REASON_BRIDGE_DOWN_READY_PRESENT


@pytest.mark.parametrize(
    "check",
    [aec.check_aec_bridge_running, aec.check_xvf_mixer_state, aec.check_audio_profile_runtime],
)
def test_a_box_with_no_chip_defers_to_the_microphone_row(monkeypatch, check):
    """See ADR-0340 and ADR-0450."""
    _stub_unit_active_states(monkeypatch, {})
    monkeypatch.setattr(xvf3800, "is_present", lambda: False)
    _evidence.evidence.seed("mic_presence", MicPresence(present=False))

    result = check()

    assert (result.status, result.reason) == ("skipped", aec.REASON_MIC_ABSENT_DEFERRED)


@pytest.mark.parametrize("check", [aec.check_aec_bridge_running, aec.check_xvf_mixer_state])
def test_a_direct_microphone_has_no_echo_cancel_by_design(monkeypatch, check):
    _stub_unit_active_states(monkeypatch, {})
    monkeypatch.setattr(xvf3800, "is_present", lambda: False)
    _evidence.evidence.seed("mic_presence", MicPresence(present=True))

    result = check()

    assert (result.status, result.reason) == ("skipped", aec.REASON_DIRECT_MIC_BY_DESIGN)


@pytest.mark.parametrize("capture_channels", [None, 2])
def test_a_chip_on_the_bus_without_its_six_channels_still_warns(
    monkeypatch, capture_channels
):
    _stub_unit_active_states(monkeypatch, {})
    monkeypatch.setattr(xvf3800, "is_present", lambda: True)
    monkeypatch.setattr(xvf3800, "capture_channels", lambda: capture_channels)
    _evidence.evidence.seed("mic_presence", MicPresence(present=False))

    result = aec.check_aec_bridge_running()

    assert (result.status, result.reason) == ("warn", aec.REASON_BRIDGE_WRONG_FIRMWARE)


_CHIP_ENV = {
    "JASPER_MIC_DEVICE": "udp:9876",
    "JASPER_AEC_MIC_DEVICE": "Array",
    "JASPER_AEC_CHIP_AEC_ENABLED": "1",
}
_SIX_CHANNEL_XVF = MicProbe(
    xvf_present=True,
    capture_channels=6,
    alsa_card_name="Array",
    variant_id="xvf3800_legacy_square_6ch",
    geometry="square",
    chip_beam_plan="xvf_square_fixed_150_210",
    chip_aec_supported=True,
)


@pytest.mark.parametrize(
    ("disposition", "env", "status"),
    [
        (chip_aec_health.APPLIED, {}, "ok"),
        # The chip cancels on an unproven K; the alignment row carries the ask.
        (chip_aec_health.COMMISSION_REQUIRED, {}, "ok"),
        # The chip is bypassed until outputd loads its declaration.
        (chip_aec_health.OUTPUTD_ENV_STALE, {}, "warn"),
        (
            chip_aec_health.BRIDGE_FAILED,
            {"JASPER_AEC_CHIP_AEC_ENABLED": "0"},
            "warn",
        ),
        # The saved AEC card is not the detected XVF.
        (chip_aec_health.APPLIED, {"JASPER_AEC_MIC_DEVICE": "L16K6Ch"}, "warn"),
    ],
    ids=["ready", "recommission", "wait-outputd", "fault", "stale-saved-card"],
)
def test_audio_profile_row_follows_echo_cancelling(disposition, env, status):
    record = chip_aec_health.alignment_health(disposition).to_env()
    result = aec._assess_audio_profile(
        aec._audio_profile_status_for_doctor(
            bridge_active=True,
            env={**_CHIP_ENV, **record, **env},
            mic_probe=_SIX_CHANNEL_XVF,
        )
    )

    assert result.status == status
    assert result.reason == (
        aec.REASON_AUDIO_PROFILE_OK
        if status == "ok"
        else aec.REASON_AUDIO_PROFILE_NEEDS_ATTENTION
    )
