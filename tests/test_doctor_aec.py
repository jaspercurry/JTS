# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Unit tests for the jasper-doctor aec domain."""

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from jasper.aec.bridge_telemetry import BRIDGE_STATS_SCHEMA_VERSION
from jasper.chip_aec import health as chip_aec_health
from jasper.runtime_config.audio_profile_state import MicProbe, RuntimeAecEnv, intent_from_env
from jasper.cli.doctor import _evidence, aec
from jasper.control import aec_endpoints

from .doctor_test_support import _stub_unit_active_states


# --------------------------------------------- AEC bridge output assessment

# The fixed monotonic clock every fixture here shares with the doctor: the
# snapshot's window timestamps are read against it.
_NOW_MONOTONIC = 1_000.0
_WINDOW_MONOTONIC_MS = 999_000.0


def _window(
    *,
    ref: int,
    mic: int,
    monotonic_ms: float = _WINDOW_MONOTONIC_MS,
) -> dict:
    """One entry of the bridge snapshot's `rms.windows` list."""
    return {"ref": ref, "mic": mic, "monotonic_ms": monotonic_ms}


def _windows(entries: list[dict]) -> list:
    """Fixture entries read back through the real snapshot reader."""
    return aec._rms_windows_from_stats(
        {
            "schema_version": BRIDGE_STATS_SCHEMA_VERSION,
            "rms": {"windows": entries},
        },
        _NOW_MONOTONIC,
    )


def _bridge_reference_stats(
    source: str,
    *,
    now: float = 1_000.0,
    age_sec: float = 1.0,
    endpoint: str = "127.0.0.1:9891",
) -> dict:
    identity = {"ref_source": source}
    if source == "outputd_udp":
        identity["outputd_ref_udp"] = endpoint
    return {
        "updated_epoch_sec": now - age_sec,
        "active_capture_plan": {"mic_reference_identity": identity},
    }


def _outputd_reference_status(
    *,
    target: object = "127.0.0.1:9891",
    active: bool = True,
    error_count: int = 0,
) -> dict:
    return {
        "reference_outputs": {
            "udp_target": target,
            "udp_active": active,
            "udp_error_count": error_count,
        },
    }


def _silent_ref_entries(count: int = 8) -> list[dict]:
    """Mic loud acoustically throughout, ref silent throughout: the PR #75
    dsnoop rate-lock signature, and the regression this check exists for."""
    return [_window(ref=0, mic=2_500)] * count


def _healthy_entries(count: int = 8) -> list[dict]:
    return [_window(ref=1_200, mic=2_400)] * count


@pytest.mark.parametrize(
    "entries, status, reason",
    [
        # An active bridge publishes a window every RMS_LOG_INTERVAL_SEC
        # (jasper/cli/aec_bridge.py): none is missing evidence.
        ([], "warn", aec.REASON_BRIDGE_OUTPUT_NO_WINDOWS),
        # A window older than the assessed span is history, not evidence:
        # the stats writer republishes it long after the loop wedged.
        (
            [
                _window(
                    ref=1_200, mic=2_400,
                    monotonic_ms=_WINDOW_MONOTONIC_MS - 91_000,
                )
            ],
            "warn",
            aec.REASON_BRIDGE_OUTPUT_NO_WINDOWS,
        ),
        # Mic and ref both quiet — the speaker has been idle.
        (
            [_window(ref=0, mic=200)] * 10,
            "ok",
            aec.REASON_BRIDGE_OUTPUT_CHIP_ONLY,
        ),
        (_healthy_entries(), "ok", aec.REASON_BRIDGE_OUTPUT_CHIP_ONLY),
        (_silent_ref_entries(), "fail", aec.REASON_BRIDGE_OUTPUT_REF_SILENT),
        # Exactly one healthy_ref window flips the silent-ref pattern from fail
        # to ok: if the ref chain proved itself once, it is trusted.
        (
            _silent_ref_entries(7)
            + [_window(ref=300, mic=400)],
            "ok",
            aec.REASON_BRIDGE_OUTPUT_REF_PROVEN_HEALTHY,
        ),
        # 1-4 silent-ref windows are below the 5-count alarm but still
        # surfaced, so an intermittent glitch is visible before it tips over.
        (
            _healthy_entries(6)
            + [_window(ref=0, mic=2_200)] * 3,
            "ok",
            aec.REASON_BRIDGE_OUTPUT_CHIP_ONLY,
        ),
    ],
    ids=["empty", "aged-out", "idle", "healthy", "silent-ref",
         "one-healthy-window", "below-alarm"],
)
def test_assess_aec_bridge_output_verdicts(entries, status, reason):
    r = aec._assess_aec_bridge_output(_windows(entries))

    assert r.status == status
    assert r.reason == reason


def test_assess_aec_output_silent_ref_with_a_healthy_window_names_the_cause():
    """The 2026-05-16 false positive: loud room voice pushes silent_ref over
    threshold while at least one window proves the ref chain alive."""
    r = aec._assess_aec_bridge_output(
        _windows(
            _silent_ref_entries(5)
            + [
                _window(ref=800, mic=2_400),
                _window(ref=1_100, mic=2_800),
            ]
        )
    )

    assert r.status == "ok"
    assert r.reason == aec.REASON_BRIDGE_OUTPUT_REF_PROVEN_HEALTHY


@pytest.mark.parametrize(
    "music_chain_active, status",
    [(False, "ok"), (True, "fail")],
    ids=["loopback-closed", "loopback-open"],
)
def test_assess_aec_output_relaxes_only_on_positive_idle_evidence(
    music_chain_active, status
):
    """A silent ref is expected, not suspicious, when no renderer is writing
    the loopback — so a pure-voice session does not read as a degraded bridge.
    The guard relaxes only on positive evidence of an idle loopback, never on
    uncertainty."""
    r = aec._assess_aec_bridge_output(
        _windows(_silent_ref_entries()), music_chain_active=music_chain_active
    )

    assert r.status == status
    assert r.reason == (
        aec.REASON_BRIDGE_OUTPUT_REF_SILENT_NO_MUSIC
        if status == "ok"
        else aec.REASON_BRIDGE_OUTPUT_REF_SILENT
    )


@pytest.mark.parametrize(
    "bridge_stats, outputd_status, reason",
    [
        # No stats at all: nothing can be named.
        (None, None, "REASON_BRIDGE_OUTPUT_REF_SILENT"),
        (
            _bridge_reference_stats("outputd_udp"),
            _outputd_reference_status(error_count=3),
            "REASON_BRIDGE_OUTPUT_REF_SILENT_UNCONFIRMED",
        ),
        # Publisher and receiver disagree: both hops need reconciling.
        (
            _bridge_reference_stats("outputd_udp", endpoint="127.0.0.1:9891"),
            _outputd_reference_status(
                target="127.0.0.1:9999", active=False, error_count=4
            ),
            "REASON_BRIDGE_OUTPUT_REF_SILENT_ENDPOINT_MISMATCH",
        ),
        # A stats file still claiming source=alsa names a producer that no
        # longer exists, so the generic (can't-name-a-hop) reason wins —
        # `_bridge_reference_provenance` never resolves a non-outputd_udp
        # source.
        (_bridge_reference_stats("alsa"), None, "REASON_BRIDGE_OUTPUT_REF_SILENT"),
        (
            _bridge_reference_stats("future_transport"),
            _outputd_reference_status(),
            "REASON_BRIDGE_OUTPUT_REF_SILENT",
        ),
        (
            {
                "updated_epoch_sec": 999.0,
                "active_capture_plan": {"mic_reference_identity": "malformed"},
            },
            _outputd_reference_status(),
            "REASON_BRIDGE_OUTPUT_REF_SILENT",
        ),
        (
            _bridge_reference_stats("outputd_udp", age_sec=31.0),
            _outputd_reference_status(),
            "REASON_BRIDGE_OUTPUT_REF_SILENT",
        ),
    ],
    ids=["no-stats", "outputd-udp", "endpoint-mismatch", "retired-alsa",
         "unknown-source", "malformed-identity", "stale-stats"],
)
def test_assess_aec_output_remediation_names_only_a_hop_it_can_prove(
    bridge_stats, outputd_status, reason
):
    """The reason names which hop the remediation could localize to; every
    malformed/missing/retired-source provenance collapses to the same
    can't-name-a-hop reason rather than a reason built from data it did not
    prove."""
    result = aec._assess_aec_bridge_output(
        _windows(_silent_ref_entries()),
        bridge_stats=bridge_stats,
        outputd_status=outputd_status,
        now=1_000.0,
    )

    assert result.status == "fail"
    assert result.reason == getattr(aec, reason)


@pytest.mark.parametrize(
    "outputd_status",
    [
        {"reference_outputs": {"udp_active": True, "udp_error_count": 0}},
        _outputd_reference_status(target=9891),
        _outputd_reference_status(target="not-an-endpoint"),
    ],
    ids=["missing", "non-string", "malformed"],
)
def test_assess_aec_output_unusable_outputd_target_is_comparison_neutral(
    outputd_status,
):
    result = aec._assess_aec_bridge_output(
        _windows(_silent_ref_entries()),
        bridge_stats=_bridge_reference_stats("outputd_udp"),
        outputd_status=outputd_status,
        now=1_000.0,
    )

    assert result.status == "fail"
    assert result.reason == aec.REASON_BRIDGE_OUTPUT_REF_SILENT_TARGET_UNKNOWN


@pytest.mark.parametrize(
    "stats, expected",
    [
        # A JSON-valid but absurd integer must not be trusted as a timestamp.
        (
            json.loads(
                '{"updated_epoch_sec":'
                + "1" + ("0" * 4_000)
                + ',"active_capture_plan":{"mic_reference_identity":'
                '{"ref_source":"outputd_udp",'
                '"outputd_ref_udp":"127.0.0.1:9891"}}}'
            ),
            None,
        ),
        (_bridge_reference_stats("outputd_udp", now=1_000.0, age_sec=-1.0), None),
    ],
    ids=["oversized-timestamp", "future-timestamp"],
)
def test_bridge_reference_provenance_rejects_untrustworthy_timestamps(
    stats, expected
):
    assert aec._bridge_reference_provenance(stats, 1_000.0) is expected


def test_check_aec_output_health_uses_live_outputd_status_on_failure(monkeypatch):
    _stage_bridge_windows(monkeypatch, _silent_ref_entries())
    monkeypatch.setattr(
        aec,
        "_read_outputd_status_for_aec_reference",
        lambda: _outputd_reference_status(error_count=7),
    )

    result = aec.check_aec_bridge_output_health()

    assert result.status == "fail"
    # Only reachable once the LIVE outputd status (not a stale/absent one)
    # confirms the endpoint matches and the publisher reports active.
    assert result.reason == aec.REASON_BRIDGE_OUTPUT_REF_SILENT_UNCONFIRMED


def test_check_aec_output_health_skips_outputd_status_when_reference_is_healthy(
    monkeypatch,
):
    _stage_bridge_windows(monkeypatch, _healthy_entries())
    monkeypatch.setattr(
        aec,
        "_read_outputd_status_for_aec_reference",
        lambda: pytest.fail("healthy passive check must not probe outputd STATUS"),
    )

    result = aec.check_aec_bridge_output_health()

    assert result.status == "ok"
    assert result.reason == aec.REASON_BRIDGE_OUTPUT_CHIP_ONLY


def test_check_aec_output_health_skips_when_bridge_not_running(monkeypatch):
    """Nothing of this check's own domain (RMS windows, reference stats)
    exists to assess without a running bridge — that is a skip, not an ok,
    and the row it defers to is check_aec_bridge_running."""
    monkeypatch.setattr(aec, "parked_follower_result", lambda _label: None)
    _stub_unit_active_states(monkeypatch, {})

    result = aec.check_aec_bridge_output_health()

    assert result.status == "skipped"
    assert result.reason == aec.REASON_BRIDGE_OUTPUT_BRIDGE_NOT_RUNNING


def _fake_journalctl_failure() -> SimpleNamespace:
    """A failed ``journalctl`` invocation: non-zero exit, no stdout."""
    return SimpleNamespace(returncode=1, stdout="", stderr="journalctl: failed")


def _no_subprocess(*_args, **_kwargs):
    """`check_aec_bridge_output_health` reads only the bridge's stats
    snapshot, so any fork from it is a regression."""
    pytest.fail("check_aec_bridge_output_health must fork no subprocess")


def _stage_bridge_windows(monkeypatch, entries: list[dict]) -> None:
    stats = _reference_input_stats(rms_entries=entries)
    monkeypatch.setattr(aec, "parked_follower_result", lambda _label: None)
    _stub_unit_active_states(monkeypatch, {"jasper-aec-bridge.service": "active"})
    monkeypatch.setattr(aec, "run", _no_subprocess)
    monkeypatch.setattr(aec, "_loopback_playback_active", lambda: True)
    monkeypatch.setattr(aec, "_read_bridge_stats_snapshot", lambda: stats)
    monkeypatch.setattr(aec.time, "time", lambda: 50_000.0)
    monkeypatch.setattr(aec.time, "monotonic", lambda: _NOW_MONOTONIC)


def test_loopback_playback_active_reads_proc_status(tmp_path):
    """Helper must report True for any non-closed subdev and False when
    every subdev is closed. Verifies the first-line strip-and-compare
    against the actual /proc/asound status file format (single word
    `closed` vs `state: RUNNING\\n…`)."""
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
        # All closed → inactive.
        assert aec._loopback_playback_active() is False
        # Flip sub2 to RUNNING → active. The reader is cached per doctor run
        # (ADR-0233 rule 4), so simulate a fresh run rather than expecting a
        # second call within the same run to re-read /proc.
        _evidence.evidence.reset()
        (fake_root / "sub2" / "status").write_text(
            "state: RUNNING\nowner_pid   : 12345\n"
        )
        assert aec._loopback_playback_active() is True

    # No status files at all (e.g., snd-aloop not loaded) → inactive,
    # never raises.
    _evidence.evidence.reset()
    with patch("glob.glob", return_value=[]):
        assert aec._loopback_playback_active() is False


def _reference_input_stats(
    *,
    now_monotonic: float = _NOW_MONOTONIC,
    schema_version: int = 5,
    rms_entries: list[dict] | None = None,
    snapshot_age_sec: float = 0.5,
    process_age_sec: float = 60.0,
    updated_epoch_sec: float = 50_000.0,
    started_epoch_sec: float = 40_000.0,
    source: str = "outputd_udp",
    endpoint: str = "127.0.0.1:9891",
    frames_enqueued: int = 100,
    last_frame_age_ms: float | None = 100.0,
    ref_starved_frames: int = 0,
) -> dict:
    return {
        "schema_version": schema_version,
        "updated_epoch_sec": updated_epoch_sec,
        "started_epoch_sec": started_epoch_sec,
        "active_capture_plan": {
            "mic_reference_identity": {
                "ref_source": source,
                "outputd_ref_udp": endpoint,
            }
        },
        "reference_input": {
            "source": source,
            "endpoint": endpoint,
            "frames_enqueued": frames_enqueued,
            "last_frame_age_ms": last_frame_age_ms,
            "snapshot_monotonic_ms": (
                now_monotonic - snapshot_age_sec
            ) * 1000,
            "process_age_ms": max(
                0.0,
                process_age_sec - snapshot_age_sec,
            ) * 1000,
        },
        "counters": {"ref_starved_frames": ref_starved_frames},
        "rms": {"windows": [] if rms_entries is None else rms_entries},
    }


def _active_outputd_reference_status(
    *,
    target: str = "127.0.0.1:9891",
    active: bool = True,
    errors: int = 0,
) -> dict:
    return {
        "reference_outputs": {
            "udp_target": target,
            "udp_active": active,
            "udp_error_count": errors,
        }
    }


def _assess_reference_stats(stats: dict, *, now_monotonic: float = _NOW_MONOTONIC):
    return aec._assess_aec_reference_input_from_stats(
        stats,
        now_monotonic,
        expected_endpoint="127.0.0.1:9891",
        outputd_status=_active_outputd_reference_status(),
    )


@pytest.mark.parametrize(
    ("stats_kwargs", "expected_status", "expected_startup_grace", "expected_reason"),
    [
        ({}, "ok", False, "REASON_REF_RECEIVER_CURRENT"),
        (
            {"frames_enqueued": 0, "last_frame_age_ms": None},
            "fail", False, "REASON_REF_ZERO_FRAMES_AFTER_GRACE",
        ),
        (
            {"source": "alsa", "endpoint": "jasper_ref"},
            "fail", False, "REASON_REF_ROUTE_MISMATCH",
        ),
        (
            {"source": "outputd_udp", "endpoint": "127.0.0.1:9999"},
            "fail", False, "REASON_REF_ROUTE_MISMATCH",
        ),
        (
            {"frames_enqueued": 55_000, "last_frame_age_ms": 5_100},
            "fail", False, "REASON_REF_RECEIVER_STALE",
        ),
        (
            {
                "process_age_sec": 9.9,
                "frames_enqueued": 0,
                "last_frame_age_ms": None,
            },
            "ok", True, "REASON_REF_STARTUP_GRACE",
        ),
        # The `reference_input` block is unchanged between schema 4 and 5, so
        # a bridge that has not yet been restarted onto 5 keeps the verdict.
        (
            {"schema_version": 4, "last_frame_age_ms": 5_100},
            "fail", False, "REASON_REF_RECEIVER_STALE",
        ),
    ],
    ids=[
        "recent-receiver-ok",
        "zero-frames-after-grace-fails",
        "route-mismatch-alsa",
        "route-mismatch-wrong-udp-endpoint",
        "formerly-nonzero-now-frozen-fails",
        "young-process-explicit-grace",
        "previous-schema-keeps-the-verdict",
    ],
)
def test_assess_reference_input_status_and_grace(
    stats_kwargs, expected_status, expected_startup_grace, expected_reason,
):
    """`_assess_aec_reference_input_from_stats` derives (status, startup_grace,
    reason) from the reference-input fields against a fixed baseline
    snapshot: a fresh receiver is ok, a route mismatch or a receiver stuck
    since before its last frame both fail, zero frames past the startup
    grace fails, and a young process inside the grace window is ok with
    startup_grace=True."""
    assessed = _assess_reference_stats(_reference_input_stats(**stats_kwargs))

    assert assessed is not None
    result, startup_grace = assessed
    assert result.status == expected_status
    assert startup_grace is expected_startup_grace
    assert result.reason == getattr(aec, expected_reason)


@pytest.mark.parametrize(
    "stats",
    [
        {},
        _reference_input_stats(schema_version=3),
        _reference_input_stats(schema_version=6),
    ],
    ids=["missing-schema", "old-schema", "future-schema"],
)
def test_assess_reference_input_undeclared_schema_preserves_fallback(stats):
    assert _assess_reference_stats(stats) is None


@pytest.mark.parametrize(
    ("stats", "reason"),
    [
        (
            {
                **_reference_input_stats(),
                "reference_input": {"source": "outputd_udp"},
            },
            "REASON_REF_CONTRACT_MISSING_FIELD",
        ),
        (
            _reference_input_stats(snapshot_age_sec=31.0),
            "REASON_REF_STATS_WRITER_STALE",
        ),
        (
            _reference_input_stats(snapshot_age_sec=-0.1),
            "REASON_REF_CONTRACT_SNAPSHOT_IN_FUTURE",
        ),
        # A snapshot declaring the RMS-window schema and publishing no usable
        # block is malformed, not a rolling deploy: skipping it would hide
        # the silent-reference regression this check exists for.
        (
            {**_reference_input_stats(), "rms": {"windows": "malformed"}},
            "REASON_REF_CONTRACT_MISSING_FIELD",
        ),
        (
            {k: v for k, v in _reference_input_stats().items() if k != "rms"},
            "REASON_REF_CONTRACT_MISSING_FIELD",
        ),
    ],
    ids=["malformed", "writer-stale", "future-monotonic",
         "rms-block-malformed", "rms-block-absent"],
)
def test_assess_reference_input_declared_schema_fails_closed(stats, reason):
    assessed = _assess_reference_stats(stats)

    assert assessed is not None
    result, startup_grace = assessed
    assert result.status == "fail"
    assert startup_grace is False
    assert result.reason == getattr(aec, reason)


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("snapshot_monotonic_ms", float("nan")),
        ("snapshot_monotonic_ms", float("inf")),
        ("snapshot_monotonic_ms", -1),
        ("snapshot_monotonic_ms", 10**1000),
        ("process_age_ms", float("nan")),
        ("process_age_ms", -1),
        ("last_frame_age_ms", float("inf")),
        ("last_frame_age_ms", -1),
        ("last_frame_age_ms", 10**1000),
        ("frames_enqueued", 1 << 64),
    ],
)
def test_assess_reference_input_rejects_untrusted_numeric_fields(field, value):
    stats = _reference_input_stats()
    stats["reference_input"][field] = value

    assessed = _assess_reference_stats(stats)

    assert assessed is not None
    result, _startup_grace = assessed
    assert result.status == "fail"
    # frames_enqueued has its own dedicated uint64 bounds check (a distinct
    # branch/reason from the shared nonnegative-float validator every other
    # field here goes through).
    assert result.reason == (
        aec.REASON_REF_CONTRACT_INVALID_FRAMES_ENQUEUED
        if field == "frames_enqueued"
        else aec.REASON_REF_CONTRACT_INVALID_NUMERIC
    )


@pytest.mark.parametrize(
    ("updated_epoch_sec", "started_epoch_sec"),
    [
        (10**12, 10**12 - 60),
        (-10**12, -10**12 - 60),
    ],
    ids=["wall-clock-forward", "wall-clock-backward"],
)
def test_assess_reference_input_ignores_wall_clock_jumps(
    updated_epoch_sec,
    started_epoch_sec,
):
    fresh = _assess_reference_stats(
        _reference_input_stats(
            updated_epoch_sec=updated_epoch_sec,
            started_epoch_sec=started_epoch_sec,
            last_frame_age_ms=100,
        )
    )
    startup = _assess_reference_stats(
        _reference_input_stats(
            updated_epoch_sec=updated_epoch_sec,
            started_epoch_sec=started_epoch_sec,
            process_age_sec=9.0,
            frames_enqueued=0,
            last_frame_age_ms=None,
        )
    )
    stale = _assess_reference_stats(
        _reference_input_stats(
            updated_epoch_sec=updated_epoch_sec,
            started_epoch_sec=started_epoch_sec,
            last_frame_age_ms=9_000,
        )
    )

    assert fresh is not None and fresh[0].status == "ok" and fresh[1] is False
    assert startup is not None and startup[0].status == "ok" and startup[1] is True
    assert stale is not None and stale[0].status == "fail"
    assert fresh[0].reason == aec.REASON_REF_RECEIVER_CURRENT
    assert startup[0].reason == aec.REASON_REF_STARTUP_GRACE
    assert stale[0].reason == aec.REASON_REF_RECEIVER_STALE


def test_assess_reference_input_young_process_gets_explicit_grace():
    assessed = _assess_reference_stats(
        _reference_input_stats(
            process_age_sec=9.9,
            frames_enqueued=0,
            last_frame_age_ms=None,
        )
    )

    assert assessed is not None
    result, startup_grace = assessed
    assert result.status == "ok"
    assert startup_grace is True
    assert result.reason == aec.REASON_REF_STARTUP_GRACE


@pytest.mark.parametrize(
    ("status", "error"),
    [
        ({}, None),
        (_active_outputd_reference_status(target="127.0.0.1:9999"), None),
        (_active_outputd_reference_status(active=False, errors=2), None),
        (None, "socket unavailable"),
    ],
    ids=["missing", "non-string-target", "inactive", "unavailable"],
)
def test_reference_input_failure_localizes_outputd_without_using_it_as_proof(
    status,
    error,
):
    """Regardless of what outputd's own STATUS looks like — missing, an
    unmatched target, inactive, or unreadable — a stale receiver never gets
    talked back into a pass by anything outputd claims about the sender."""
    assessed = aec._assess_aec_reference_input_from_stats(
        _reference_input_stats(last_frame_age_ms=9_000),
        1_000.0,
        expected_endpoint="127.0.0.1:9891",
        outputd_status=status,
        outputd_status_error=error,
    )

    assert assessed is not None
    result, _startup_grace = assessed
    assert result.status == "fail"
    assert result.reason == aec.REASON_REF_RECEIVER_STALE


def test_assess_reference_input_historical_starvation_does_not_fail_recent_ref():
    assessed = _assess_reference_stats(
        _reference_input_stats(
            last_frame_age_ms=50,
            ref_starved_frames=1_000_000,
        )
    )

    assert assessed is not None
    result, _startup_grace = assessed
    assert result.status == "ok"


def _install_reference_health_check_fakes(
    monkeypatch,
    tmp_path: Path,
    *,
    stats: dict | str,
) -> list[list[str]]:
    stats_path = tmp_path / "aec_bridge_stats.json"
    stats_path.write_text(
        stats if isinstance(stats, str) else json.dumps(stats),
        encoding="utf-8",
    )
    monkeypatch.setenv("JASPER_AEC_OUTPUTD_REF_UDP_HOST", "127.0.0.1")
    monkeypatch.setenv("JASPER_AEC_OUTPUTD_REF_UDP_PORT", "9891")
    monkeypatch.setenv("JASPER_AEC_BRIDGE_STATS_PATH", str(stats_path))
    monkeypatch.setattr(aec.time, "monotonic", lambda: _NOW_MONOTONIC)
    monkeypatch.setattr(aec.time, "time", lambda: 50_000.0)
    monkeypatch.setattr(aec, "parked_follower_result", lambda _label: None)
    _stub_unit_active_states(monkeypatch, {"jasper-aec-bridge.service": "active"})
    calls: list[list[str]] = []

    def fake_outputd_status():
        calls.append(["outputd-status"])
        return _active_outputd_reference_status()

    monkeypatch.setattr(
        aec,
        "_read_outputd_status_for_aec_reference",
        fake_outputd_status,
    )

    monkeypatch.setattr(aec, "run", _no_subprocess)
    return calls


@pytest.mark.parametrize(
    (
        "stats", "loopback_active", "expected_status",
        "expected_reason", "outputd_status_calls",
    ),
    [
        (
            _reference_input_stats(last_frame_age_ms=8_000), False,
            "fail", "REASON_REF_RECEIVER_STALE", 1,
        ),
        (
            _reference_input_stats(
                last_frame_age_ms=8_000, rms_entries=_healthy_entries(8),
            ),
            False, "fail", "REASON_REF_RECEIVER_STALE", 1,
        ),
        # No readable snapshot at all: the bridge is running, so its silence
        # is missing evidence rather than a bridge predating the windows.
        ("not-json", False, "warn", "REASON_BRIDGE_OUTPUT_WINDOWS_UNREADABLE", 0),
        (
            _reference_input_stats(schema_version=4), False,
            "skipped", "REASON_BRIDGE_OUTPUT_WINDOWS_UNPUBLISHED", 0,
        ),
        # An unknown-future schema forfeits the reference contract but its
        # windows still read, so the content assessment keeps its verdict.
        (
            _reference_input_stats(schema_version=6), False,
            "warn", "REASON_BRIDGE_OUTPUT_NO_WINDOWS", 0,
        ),
        (
            _reference_input_stats(
                last_frame_age_ms=100, rms_entries=_silent_ref_entries(5),
            ),
            True, "fail", "REASON_BRIDGE_OUTPUT_REF_SILENT_UNCONFIRMED", 1,
        ),
        (
            _reference_input_stats(
                last_frame_age_ms=100,
                rms_entries=_silent_ref_entries(5)
                + [_window(ref=900, mic=2_500)],
            ),
            True, "ok", "REASON_BRIDGE_OUTPUT_REF_PROVEN_HEALTHY", 0,
        ),
    ],
    ids=[
        "usb-invisible-to-loopback",
        "rms-cannot-override-stale-receiver",
        "no-snapshot",
        "previous-schema-publishes-no-windows",
        "future-schema-keeps-window-content",
        "fresh-receiver-silent-content-fails",
        "fresh-receiver-one-healthy-window-ok",
    ],
)
def test_check_reference_freshness_and_content(
    monkeypatch,
    tmp_path: Path,
    stats,
    loopback_active,
    expected_status,
    expected_reason,
    outputd_status_calls,
):
    """The stats contract short-circuits the window content entirely and can
    never be overridden by healthy RMS history (a stale receiver fails even
    facing 8 healthy windows); an unreadable snapshot and a bridge predating
    the published windows separate missing evidence from a rolling deploy;
    and a fresh receiver still runs the content checks, where a silent
    reference fails even with sustained mic activity but one healthy window
    proves the reference chain works."""
    calls = _install_reference_health_check_fakes(
        monkeypatch,
        tmp_path,
        stats=stats,
    )
    monkeypatch.setattr(
        aec, "_loopback_playback_active", lambda: loopback_active
    )

    result = aec.check_aec_bridge_output_health()

    assert result.status == expected_status
    assert result.reason == getattr(aec, expected_reason)
    assert sum(c[0] == "outputd-status" for c in calls) == outputd_status_calls


@pytest.mark.parametrize(
    ("snapshot_age_sec", "reason"),
    [
        # Under the 30s writer-freshness limit: the snapshot itself is
        # trusted, so this is a genuinely stale RECEIVER, not a malformed
        # writer.
        (29.0, "REASON_REF_RECEIVER_STALE"),
        # Past the limit: the snapshot itself can no longer be trusted.
        (31.0, "REASON_REF_STATS_WRITER_STALE"),
    ],
    ids=["receiver-stale", "writer-stale"],
)
def test_check_declared_schema_never_ages_from_fail_into_a_skip(
    monkeypatch,
    tmp_path: Path,
    snapshot_age_sec,
    reason,
):
    calls = _install_reference_health_check_fakes(
        monkeypatch,
        tmp_path,
        stats=_reference_input_stats(
            snapshot_age_sec=snapshot_age_sec,
            last_frame_age_ms=100,
        ),
    )

    result = aec.check_aec_bridge_output_health()

    assert result.status == "fail"
    assert result.reason == getattr(aec, reason)
    assert sum(command[0] == "outputd-status" for command in calls) == 1


def test_check_malformed_declared_v4_fails_without_row_traceback(
    monkeypatch,
    tmp_path: Path,
):
    stats = _reference_input_stats()
    del stats["reference_input"]["process_age_ms"]
    calls = _install_reference_health_check_fakes(
        monkeypatch,
        tmp_path,
        stats=stats,
    )

    result = aec.check_aec_bridge_output_health()

    assert result.status == "fail"
    assert result.reason == aec.REASON_REF_CONTRACT_MISSING_FIELD
    assert sum(command[0] == "outputd-status" for command in calls) == 1


def test_check_oversized_json_integer_fails_without_a_row_traceback(
    monkeypatch,
    tmp_path: Path,
):
    """A JSON-valid but absurd integer is an untrustworthy snapshot: the row
    fails closed, never with a traceback."""
    stats = _reference_input_stats()
    stats["reference_input"]["snapshot_monotonic_ms"] = 10**4_000
    calls = _install_reference_health_check_fakes(
        monkeypatch,
        tmp_path,
        stats=stats,
    )
    monkeypatch.setattr(aec, "_loopback_playback_active", lambda: False)

    result = aec.check_aec_bridge_output_health()

    assert result.status == "fail"
    assert result.reason == aec.REASON_REF_CONTRACT_INVALID_NUMERIC
    assert sum(command[0] == "outputd-status" for command in calls) == 1


def test_reference_receiver_reports_a_different_source(
    monkeypatch,
    tmp_path: Path,
):
    stats = _reference_input_stats()
    stats["reference_input"]["source"] = "alsa"
    _install_reference_health_check_fakes(
        monkeypatch,
        tmp_path,
        stats=stats,
    )

    result = aec.check_aec_bridge_output_health()

    assert result.status == "fail"
    assert result.reason == aec.REASON_REF_ROUTE_MISMATCH


def test_reference_startup_grace_precedes_silent_content(
    monkeypatch,
    tmp_path: Path,
):
    _install_reference_health_check_fakes(
        monkeypatch,
        tmp_path,
        stats=_reference_input_stats(
            process_age_sec=3.0, rms_entries=_silent_ref_entries(8),
        ),
    )
    monkeypatch.setattr(aec, "_loopback_playback_active", lambda: True)

    result = aec.check_aec_bridge_output_health()

    assert result.status == "ok"
    assert result.reason == aec.REASON_REF_STARTUP_GRACE


def test_the_same_box_past_the_startup_grace_fails(
    monkeypatch,
    tmp_path: Path,
):
    _install_reference_health_check_fakes(
        monkeypatch,
        tmp_path,
        stats=_reference_input_stats(
            process_age_sec=60.0, rms_entries=_silent_ref_entries(8),
        ),
    )
    monkeypatch.setattr(aec, "_loopback_playback_active", lambda: True)

    result = aec.check_aec_bridge_output_health()

    assert result.status == "fail"
    assert result.reason == aec.REASON_BRIDGE_OUTPUT_REF_SILENT_UNCONFIRMED


@pytest.mark.parametrize(
    "updated_epoch_sec",
    [10**12, -(10**12)],
    ids=["future-wall-clock", "backward-wall-clock"],
)
def test_check_fresh_v4_journal_failure_uses_monotonic_identity(
    monkeypatch,
    tmp_path: Path,
    updated_epoch_sec,
):
    calls = _install_reference_health_check_fakes(
        monkeypatch,
        tmp_path,
        stats=_reference_input_stats(
            updated_epoch_sec=updated_epoch_sec,
            last_frame_age_ms=100,
            rms_entries=_silent_ref_entries(5),
        ),
    )
    monkeypatch.setattr(aec, "_loopback_playback_active", lambda: True)

    result = aec.check_aec_bridge_output_health()

    assert result.status == "fail"
    assert result.reason == aec.REASON_BRIDGE_OUTPUT_REF_SILENT_UNCONFIRMED
    assert sum(command[0] == "outputd-status" for command in calls) == 1


def test_check_fresh_v4_identity_overrides_contradictory_legacy_plan(
    monkeypatch,
    tmp_path: Path,
):
    stats = _reference_input_stats(
        last_frame_age_ms=100, rms_entries=_silent_ref_entries(5),
    )
    stats["active_capture_plan"]["mic_reference_identity"] = {
        "ref_source": "alsa",
    }
    calls = _install_reference_health_check_fakes(
        monkeypatch,
        tmp_path,
        stats=stats,
    )
    monkeypatch.setattr(aec, "_loopback_playback_active", lambda: True)

    result = aec.check_aec_bridge_output_health()

    assert result.status == "fail"
    # v4 wins: had the contradictory legacy `alsa` plan been used instead,
    # provenance would be unresolved and the reason would stay generic.
    assert result.reason == aec.REASON_BRIDGE_OUTPUT_REF_SILENT_UNCONFIRMED
    assert sum(command[0] == "outputd-status" for command in calls) == 1


# --------------------------------- Chip-AEC alignment: the record, unaltered
# ---------------------------------------------------------------------------


def _alignment_env(status: str, selection: str = "xvf_chip_aec") -> RuntimeAecEnv:
    return RuntimeAecEnv(
        chip_enabled=True,
        chip_aec_150_device="udp:9887",
        chip_aec_210_device="udp:9888",
        chip_aec_alignment=chip_aec_health.AlignmentHealth(
            status=status,
            reason="published reason",
            action=chip_aec_health.ACTION_RECOMMISSION,
            selection=selection,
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
    """One row per published verdict: the record's status decides the doctor
    result."""

    result = aec._assess_chip_aec_alignment(
        _alignment_env(status), "xvf_chip_aec",
    )

    assert result.name == "Chip-AEC alignment"
    assert result.status == expected_result
    assert result.reason == getattr(aec, expected_reason)


@pytest.mark.parametrize(
    "stamp, reading_selection, owned",
    [
        ("xvf_chip_aec", "xvf_chip_aec", True),
        ("xvf_chip_aec", "custom", False),
        ("xvf_chip_aec", "direct_mic", False),
        ("auto", "xvf_chip_aec", False),
        ("", "xvf_chip_aec", True),
        ("", "custom", False),
    ],
)
def test_chip_aec_alignment_row_serves_only_the_stamped_selection(
    stamp, reading_selection, owned,
):
    """A leftover record from a path the box has left is not a verdict here:
    an operator who toggles a leg lands on `custom` and must not keep getting
    a warning with a commission command behind it."""

    result = aec._assess_chip_aec_alignment(
        _alignment_env(chip_aec_health.STATUS_FAULT, selection=stamp),
        reading_selection,
    )

    assert result.status == ("warn" if owned else "ok")
    assert result.reason == (
        aec.REASON_ALIGNMENT_NOT_READY
        if owned
        else aec.REASON_ALIGNMENT_NO_VERDICT
    )


# ---------------------------------------------------------------------------
# aec_mode.env — one parser (env_load.parse_env_file) behind the doctor
# helpers and /aec's _read_aec_state
# ---------------------------------------------------------------------------


# (file body or None for missing, (mode, profile, JASPER_WAKE_LEG_RAW))
_MODE_FILE_CASES = {
    "missing_file": (None, ("auto", "", True)),
    "empty_file": ("", ("auto", "", True)),
    "quoted_values": (
        "JASPER_AEC_MODE=\"disabled\"\nJASPER_WAKE_LEG_RAW='0'\n"
        "JASPER_AUDIO_INPUT_PROFILE=\"xvf_chip_aec\"\n",
        ("disabled", "xvf_chip_aec", False),
    ),
    "export_lines_ignored": (
        "export JASPER_AEC_MODE=disabled\nexport JASPER_WAKE_LEG_RAW=0\n",
        ("auto", "", True),
    ),
    "trailing_comment_kept_malformed_bool_defaults": (
        "JASPER_AEC_MODE=disabled # note\nJASPER_WAKE_LEG_RAW=0 # note\n",
        ("disabled # note", "", True),
    ),
    "duplicate_key_last_wins": (
        "JASPER_AEC_MODE=disabled\nJASPER_WAKE_LEG_RAW=0\n"
        "JASPER_AEC_MODE=auto\nJASPER_WAKE_LEG_RAW=1\n",
        ("auto", "", True),
    ),
    "empty_value": ("JASPER_AEC_MODE=\nJASPER_WAKE_LEG_RAW=\n", ("auto", "", False)),
    "space_before_equals_matched": ("JASPER_AEC_MODE = disabled\n", ("disabled", "", True)),
    "unbalanced_quote_kept_verbatim": ("JASPER_AEC_MODE=\"disabled\n", ('"disabled', "", True)),
}


@pytest.mark.parametrize(
    ("body", "expected"), _MODE_FILE_CASES.values(), ids=_MODE_FILE_CASES.keys(),
)
def test_aec_mode_file_readers_share_one_parser(
    tmp_path, monkeypatch, body, expected,
):
    path = tmp_path / "aec_mode.env"
    if body is not None:
        path.write_text(body)
    monkeypatch.setattr(aec, "DEFAULT_AEC_MODE_PATH", path)
    monkeypatch.setattr(aec_endpoints, "AEC_MODE_FILE", str(path))

    assert (
        aec._aec_mode_setting(),
        aec._aec_profile_setting(),
        intent_from_env(aec._aec_mode_env()).raw_enabled,
    ) == expected
    state = aec_endpoints._read_aec_state()
    assert (state["mode"], state["leg_raw"]) == (expected[0], expected[2])


# ---------------------------------------------------------------------------
# Audio profile runtime truth — shared classifier used by /aec and doctor
# ---------------------------------------------------------------------------


def test_audio_profile_doctor_check_reports_active_chip_profile(monkeypatch):
    monkeypatch.setattr(
        aec,
        "_aec_mode_env",
        lambda: {
            "JASPER_AEC_MODE": "auto",
            "JASPER_WAKE_LEG_RAW": "1",
            "JASPER_WAKE_LEG_DTLN": "0",
            "JASPER_WAKE_LEG_CHIP_AEC": "1",
        },
    )

    status = aec._audio_profile_status_for_doctor(
        bridge_active=True,
        env={
            "JASPER_AUDIO_DAC_ID": "hifiberry_dac8x",
            "JASPER_MIC_DEVICE": "udp:9876",
            "JASPER_AEC_MIC_DEVICE": "Array",
            "JASPER_AEC_CHIP_AEC_ENABLED": "1",
            "JASPER_AEC_CHIP_AEC_ALIGNMENT_STATUS": "ready",
            "JASPER_MIC_DEVICE_CHIP_AEC_150": "udp:9887",
            "JASPER_MIC_DEVICE_CHIP_AEC_210": "udp:9888",
        },
        mic_probe=MicProbe(
            xvf_present=True,
            capture_channels=6,
            recommended_channels=6,
            variant_id="xvf3800_legacy_square_6ch",
            geometry="square",
            chip_beam_plan="xvf_square_fixed_150_210",
            chip_aec_supported=True,
        ),
    )
    result = aec._assess_audio_profile(status)

    assert result.status == "ok"
    assert result.reason == aec.REASON_AUDIO_PROFILE_OK


def test_aec_bridge_running_does_not_re_render_the_audio_profile(monkeypatch):
    """A running bridge is one fact; which AEC it carries belongs to the
    Audio profile / Chip-AEC alignment rows, so this check must not rebuild
    the profile status (a mic-firmware probe) to say it."""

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
    """The commissioner stops the AEC stack for its audible run; the doctor
    must report that as the intended state, not a red bridge failure with a
    restart remedy."""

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
    """ADR-0224. Without the ready marker systemd never even runs the start
    job, so a down bridge is a reconciler problem; with it, the bridge itself
    failed. Same severity, different diagnosis and different remedy — the row
    has to name which."""
    from jasper.mics import xvf3800

    marker = tmp_path / "aec-bridge-ready"
    monkeypatch.setenv("JASPER_AEC_BRIDGE_READY_MARKER", str(marker))
    monkeypatch.setattr(aec, "parked_follower_result", lambda _label: None)
    _stub_unit_active_states(monkeypatch, {})
    monkeypatch.setattr(aec, "_aec_mode_setting", lambda: "auto")
    monkeypatch.setattr(
        xvf3800,
        "capture_channels",
        lambda: xvf3800.RECOMMENDED_FIRMWARE.capture_channels,
    )

    withheld = aec.check_aec_bridge_running()
    marker.write_text("reason=systemd\n")
    admitted = aec.check_aec_bridge_running()

    assert withheld.status == "fail"
    assert admitted.status == "fail"
    assert withheld.reason == aec.REASON_BRIDGE_DOWN_READY_ABSENT
    assert admitted.reason == aec.REASON_BRIDGE_DOWN_READY_PRESENT


def test_audio_profile_doctor_check_warns_when_runtime_env_pending(monkeypatch):
    monkeypatch.setattr(
        aec,
        "_aec_mode_env",
        lambda: {
            "JASPER_AEC_MODE": "auto",
            "JASPER_WAKE_LEG_RAW": "1",
            "JASPER_WAKE_LEG_DTLN": "0",
            "JASPER_WAKE_LEG_CHIP_AEC": "1",
        },
    )

    status = aec._audio_profile_status_for_doctor(
        bridge_active=True,
        env={
            "JASPER_AUDIO_DAC_ID": "hifiberry_dac8x",
            "JASPER_MIC_DEVICE": "udp:9876",
            "JASPER_AEC_MIC_DEVICE": "Array",
            "JASPER_AEC_CHIP_AEC_ENABLED": "0",
            "JASPER_AEC_CHIP_AEC_ALIGNMENT_STATUS": "fault",
            "JASPER_AEC_CHIP_AEC_ALIGNMENT_REASON": (
                "chip-AEC bridge failed after alignment reapply"
            ),
            "JASPER_AEC_CHIP_AEC_ALIGNMENT_ACTION": (
                "Inspect jasper-aec-bridge, then run the reconciler"
            ),
            "JASPER_MIC_DEVICE_CHIP_AEC_150": "",
            "JASPER_MIC_DEVICE_CHIP_AEC_210": "",
        },
        mic_probe=MicProbe(
            xvf_present=True,
            capture_channels=6,
            recommended_channels=6,
            variant_id="xvf3800_legacy_square_6ch",
            geometry="square",
            chip_beam_plan="xvf_square_fixed_150_210",
        ),
    )
    result = aec._assess_audio_profile(status)

    assert result.status == "warn"
    assert result.reason == aec.REASON_AUDIO_PROFILE_NEEDS_ATTENTION


def test_audio_profile_doctor_check_names_stale_saved_aec_card(monkeypatch):
    monkeypatch.setattr(
        aec,
        "_aec_mode_env",
        lambda: {
            "JASPER_AEC_MODE": "auto",
            "JASPER_WAKE_LEG_RAW": "0",
            "JASPER_WAKE_LEG_DTLN": "0",
            "JASPER_WAKE_LEG_CHIP_AEC": "1",
        },
    )

    status = aec._audio_profile_status_for_doctor(
        bridge_active=False,
        env={
            "JASPER_AUDIO_DAC_ID": "hifiberry_dac8x",
            "JASPER_MIC_DEVICE": "udp:9876",
            "JASPER_AEC_MIC_DEVICE": "L16K6Ch",
            "JASPER_AEC_CHIP_AEC_ENABLED": "0",
        },
        mic_probe=MicProbe(
            xvf_present=True,
            capture_channels=6,
            recommended_channels=6,
            alsa_card_name="Array",
            variant_id="xvf3800_legacy_square_6ch",
            geometry="square",
            chip_beam_plan="xvf_square_fixed_150_210",
        ),
    )
    result = aec._assess_audio_profile(status)

    assert result.status == "warn"
    assert result.reason == aec.REASON_AUDIO_PROFILE_NEEDS_ATTENTION


def test_audio_validation_advisory_ok_when_chip_aec_not_requested():
    result = aec._assess_audio_validation_summary(
        {
            "state": "missing",
            "status": "unknown",
            "artifact_path": "/var/lib/jasper/audio-validation",
            "reason": "artifact not found",
        },
        requested_profile="direct_mic",
    )

    assert result.status == "ok"
    assert result.reason == aec.REASON_VALIDATION_NOT_CHIP_PROFILE


@pytest.mark.parametrize(
    "summary, expected_status",
    [
        pytest.param(
            {
                "state": "missing",
                "status": "unknown",
                "artifact_path": "/var/lib/jasper/audio-validation",
                "reason": "artifact not found",
            },
            "ok",
            id="no_artifact",
        ),
        pytest.param(
            {
                "state": "current",
                "status": "warn",
                "recommendation": "run_hardware_validation",
                "artifact_path": "/var/lib/jasper/audio-validation/latest.json",
            },
            "ok",
            id="run_hardware_validation",
        ),
        pytest.param(
            {
                "state": "current",
                "status": "warn",
                "recommendation": "run_drift_delay_validation",
                "artifact_path": "/var/lib/jasper/audio-validation/latest.json",
            },
            "ok",
            id="run_drift_delay_validation",
        ),
        # A current artifact whose rollup FAILED is an observed defect, not a
        # measurement that was never taken.
        pytest.param(
            {
                "state": "current",
                "status": "fail",
                "recommendation": "fix_outputd_chip_reference_before_chip_aec",
                "artifact_path": "/var/lib/jasper/audio-validation/latest.json",
            },
            "warn",
            id="current_fail",
        ),
    ],
)
def test_audio_validation_advisory_status_for_chip_aec(summary, expected_status):
    result = aec._assess_audio_validation_summary(
        summary, requested_profile="xvf_chip_aec",
    )

    assert result.status == expected_status
    assert result.reason == aec.REASON_VALIDATION_ADVISORY


@pytest.mark.parametrize(
    ("dac_id", "check_overrides", "expected_reason"),
    [
        ("hifiberry_dac8x", {}, aec.REASON_VALIDATION_PASSIVE_EVIDENCE),
        ("apple_usb_c_dongle", {}, aec.REASON_VALIDATION_PASSIVE_EVIDENCE),
        # ADR-0450: the output DAC no longer gates chip AEC.
        ("innomaker_hifi_amp_pro", {}, aec.REASON_VALIDATION_PASSIVE_EVIDENCE),
        ("unknown", {}, aec.REASON_VALIDATION_PASSIVE_EVIDENCE),
        (
            "apple_usb_c_dongle",
            {"chip_convergence": "fail"},
            aec.REASON_VALIDATION_ADVISORY,
        ),
    ],
)
def test_audio_validation_passive_evidence_needs_every_required_check(
    dac_id, check_overrides, expected_reason
):
    statuses = {
        name: "pass" for name in aec._CHIP_AEC_PASSIVE_REQUIRED_CHECKS
    }
    statuses.update({"bridge_counters": "warn", "measured_drift_delay": "not_run"})
    statuses.update(check_overrides)
    result = aec._assess_audio_validation_summary(
        {
            "state": "current",
            "status": "warn",
            "recommendation": "run_drift_delay_validation",
            "artifact_path": "/var/lib/jasper/audio-validation/latest.json",
            "hardware": {"mic_id": "xvf3800", "dac_id": dac_id},
            "check_statuses": statuses,
        },
        requested_profile="xvf_chip_aec",
    )

    assert result.status == "ok"
    assert result.reason == expected_reason


def test_audio_validation_readiness_filters_current_hardware(monkeypatch):
    captured = {}

    monkeypatch.setattr(
        aec,
        "_audio_profile_status_for_doctor",
        lambda: {"audio_profile": {"requested": "xvf_chip_aec"}},
    )
    monkeypatch.setattr(
        aec,
        "_shared_parse_env_file",
        lambda _path: {"JASPER_AUDIO_DAC_ID": "apple_usb_c_dongle"},
    )
    monkeypatch.setattr(
        aec,
        "_audio_validation_filter_kwargs",
        lambda **kwargs: {
            "requested_profile": kwargs["requested_profile"],
            "mic_id": "xvf3800",
            "dac_id": "apple_usb_c_dongle",
        },
    )

    def fake_summary(**kwargs):
        captured.update(kwargs)
        return {
            "state": "current",
            "status": "pass",
            "artifact_path": "/var/lib/jasper/audio-validation/latest.json",
        }

    monkeypatch.setattr(aec, "_audio_validation_summary", fake_summary)

    result = aec.check_audio_validation_readiness()

    assert result.status == "ok"
    assert result.reason == aec.REASON_VALIDATION_CURRENT_PASS
    assert captured == {
        "requested_profile": "xvf_chip_aec",
        "mic_id": "xvf3800",
        "dac_id": "apple_usb_c_dongle",
    }
