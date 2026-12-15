# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""Evaluate runtime readiness for audio-validation reports."""

from __future__ import annotations

import os
import socket
import time
from datetime import datetime
from collections.abc import Mapping, Sequence
from typing import Any, cast

from jasper.aec.bridge_telemetry import bridge_stats_freshness
from jasper.audio_resources import audio_validation_artifacts as artifacts
from jasper.platform.env_load import parse_env_file
from jasper.platform.service_units import (
    AEC_BRIDGE_SERVICE,
    OUTPUTD_SERVICE,
    JASPER_VOICE_SERVICE,
)
from jasper.playback_state.install_profile import BUILD_MANIFEST_FILE


DEFAULT_CHIP_WAKE_LEGS = ("on",)

# Read-only JSON: Sequence and Mapping are covariant, so a list[str] or a
# dict[str, int] fits here where list/dict[str, JsonValue] are invariant.
JsonInput = None | bool | int | float | str | Sequence["JsonInput"] | Mapping[str, "JsonInput"]


def _check(
    status: str,
    *,
    summary: str,
    required: bool = True,
    observed: JsonInput = None,
    expected: JsonInput = None,
) -> dict[str, artifacts.JsonValue]:
    out: dict[str, artifacts.JsonValue] = {
        "status": status,
        "required": required,
        "summary": summary,
    }
    # Callers pass only lists, dicts and scalars: a JsonValue at runtime.
    if observed is not None:
        out["observed"] = cast("artifacts.JsonValue", observed)
    if expected is not None:
        out["expected"] = cast("artifacts.JsonValue", expected)
    return out


def _rollup_status(checks: Mapping[str, Mapping[str, Any]]) -> str:
    required = [check for check in checks.values() if check.get("required", True)]
    if any(check.get("status") == "fail" for check in required):
        return "fail"
    if any(check.get("status") != "pass" for check in required):
        return "warn"
    return "pass"


def _readiness_recommendation(checks: Mapping[str, Mapping[str, Any]]) -> str:
    failed = [name for name, check in checks.items() if check.get("status") == "fail"]
    if "mic_detected" in failed:
        return "connect_xvf_6ch_for_chip_aec"
    if "runtime_profile" in failed or "runtime_env" in failed:
        return "run_reconciler_or_select_chip_aec_before_validating"
    if "dac_reference" in failed:
        return "fix_outputd_chip_reference_before_chip_aec"
    if "service_state" in failed:
        return "fix_audio_services_before_chip_aec"
    runtime_unknown = [
        name
        for name, check in checks.items()
        if check.get("required", True) and check.get("status") in {"unknown", "not_run"}
    ]
    if runtime_unknown:
        return "fix_runtime_observability_before_hardware_validation"
    return "run_hardware_validation"


def _runtime_identity_check(
    system_env: Mapping[str, str],
) -> dict[str, artifacts.JsonValue]:
    build_env = parse_env_file(str(BUILD_MANIFEST_FILE))
    observed = {
        "system_hostname": socket.gethostname(),
        "jasper_hostname": (
            system_env.get("JASPER_HOSTNAME") or os.environ.get("JASPER_HOSTNAME") or ""
        ),
        "build_sha": build_env.get("JASPER_GIT_SHA", ""),
        "build_branch": build_env.get("JASPER_GIT_BRANCH", ""),
        "installed_at": build_env.get("JASPER_INSTALL_AT", ""),
    }
    return _check(
        "pass",
        required=False,
        summary="Pi/runtime identity captured for artifact attribution.",
        observed=observed,
    )


def _runtime_profile_check(
    profile_status: Mapping[str, Any], profile: str
) -> dict[str, artifacts.JsonValue]:
    audio_profile = profile_status.get("audio_profile") or {}
    observed = {
        "active": audio_profile.get("active"),
        "state": audio_profile.get("state"),
        "reason": audio_profile.get("reason"),
    }
    if audio_profile.get("active") == profile:
        return _check(
            "pass", summary="Chip-AEC profile is active.", observed=observed
        )
    return _check(
        "fail",
        summary="Chip-AEC profile is not the active runtime profile.",
        observed=observed,
        expected={"active": profile},
    )


def _runtime_env_check(runtime: Any) -> dict[str, artifacts.JsonValue]:
    observed = {
        "primary_device": getattr(runtime, "primary_device", ""),
        "aec_device": getattr(runtime, "aec_device", ""),
        "chip_enabled": getattr(runtime, "chip_enabled", False),
    }
    if observed["chip_enabled"] and str(observed["primary_device"]).startswith("udp:"):
        return _check(
            "pass",
            summary="Reconciler-applied chip-AEC env is present.",
            observed=observed,
        )
    return _check(
        "fail",
        summary="Reconciler-applied chip-AEC env is incomplete.",
        observed=observed,
    )


def _service_state_check(
    service_states: Mapping[str, str],
) -> dict[str, artifacts.JsonValue]:
    required_units = (
        OUTPUTD_SERVICE,
        AEC_BRIDGE_SERVICE,
        "jasper-aec-init.service",
        JASPER_VOICE_SERVICE,
    )
    missing = {
        unit: service_states.get(unit, "unknown")
        for unit in required_units
        if service_states.get(unit) != "active"
    }
    if not missing:
        return _check(
            "pass",
            summary="Required chip-AEC services are active.",
            observed=dict(service_states),
        )
    return _check(
        "fail",
        summary="One or more required chip-AEC services are not active.",
        observed=dict(service_states),
        expected={unit: "active" for unit in required_units},
    )


def _dac_reference_check(
    outputd_status: Mapping[str, Any] | None,
) -> dict[str, artifacts.JsonValue]:
    if not isinstance(outputd_status, Mapping):
        return _check(
            "unknown",
            summary="outputd STATUS was unavailable; speaker-reference state could not be read.",
        )
    refs = outputd_status.get("reference_outputs")
    if not isinstance(refs, Mapping):
        return _check(
            "unknown",
            summary="outputd STATUS does not expose reference_outputs.",
        )
    observed = {
        "speaker_reference_source": refs.get("speaker_reference_source"),
        "speaker_reference_active": refs.get("speaker_reference_active"),
        "speaker_reference_channels": refs.get("speaker_reference_channels"),
        "chip_ref_pcm": refs.get("chip_ref_pcm"),
        "chip_ref_sample_rate": refs.get("chip_ref_sample_rate"),
        "chip_ref_period_frames": refs.get("chip_ref_period_frames"),
        "chip_ref_buffer_frames": refs.get("chip_ref_buffer_frames"),
        "udp_target": refs.get("udp_target"),
    }
    if (
        observed["speaker_reference_source"] == "outputd_final_electrical"
        and observed["speaker_reference_channels"] == 2
        and observed["chip_ref_pcm"]
        and observed["udp_target"]
        and observed["chip_ref_sample_rate"] == 16000
    ):
        return _check(
            "pass",
            summary="outputd exposes the speaker monitor plus chip PCM reference outputs.",
            observed=observed,
        )
    return _check(
        "fail",
        summary="outputd speaker/chip reference outputs are not fully configured.",
        observed=observed,
        expected={
            "speaker_reference_source": "outputd_final_electrical",
            "speaker_reference_channels": 2,
            "chip_ref_pcm": "non-empty",
            "udp_target": "non-empty",
            "chip_ref_sample_rate": 16000,
        },
    )


def _wake_legs_check(
    voice_wake_legs: set[str] | None,
) -> dict[str, artifacts.JsonValue]:
    expected = set(DEFAULT_CHIP_WAKE_LEGS)
    if voice_wake_legs is None:
        return _check(
            "unknown",
            summary="jasper-voice wake-leg runtime state was unavailable.",
            expected=sorted(expected),
        )
    missing = expected - voice_wake_legs
    unexpected = voice_wake_legs - expected
    if not missing and not unexpected:
        return _check(
            "pass",
            summary="jasper-voice has armed the expected chip-AEC wake legs.",
            observed=sorted(voice_wake_legs),
            expected=sorted(expected),
        )
    if unexpected:
        return _check(
            "fail",
            summary="jasper-voice has armed unexpected chip-AEC wake legs.",
            observed=sorted(voice_wake_legs),
            expected=sorted(expected),
        )
    return _check(
        "fail",
        summary="jasper-voice has not armed every expected chip-AEC wake leg.",
        observed=sorted(voice_wake_legs),
        expected=sorted(expected),
    )


def _bridge_stats_check(
    stats: Mapping[str, Any] | None, now: datetime
) -> dict[str, artifacts.JsonValue]:
    if not isinstance(stats, Mapping):
        return _check("unknown", summary="AEC bridge stats snapshot is unavailable.")
    counters = stats.get("counters")
    if not isinstance(counters, Mapping):
        return _check("unknown", summary="AEC bridge stats snapshot has no counters.")
    # Judged at `now`, not at call time: the hardware run judges its first
    # sample again after the observe window.
    freshness = bridge_stats_freshness(
        stats, time.monotonic() - (time.time() - now.timestamp()),
    )
    age_sec = freshness.age_sec
    if age_sec is not None and age_sec < 0:  # sampled after `now` was taken
        age_sec = 0.0
    queue_drops = counters.get("queue_drops")
    udp_drops = counters.get("udp_send_drops_by_leg")
    ref_starved = int(counters.get("ref_starved_frames", 0) or 0)
    observed = {
        "age_seconds": round(age_sec, 3) if age_sec is not None else None,
        "frames_processed": counters.get("frames_processed"),
        "ref_starved_frames": ref_starved,
        "queue_drops": queue_drops if isinstance(queue_drops, dict) else None,
        "udp_send_drops_by_leg": udp_drops if isinstance(udp_drops, dict) else None,
        "packets_sent_by_leg": counters.get("packets_sent_by_leg"),
    }
    if freshness.state == "stale":
        return _check("warn", summary="AEC bridge stats are stale.", observed=observed)
    drop_total = ref_starved
    for group in (queue_drops, udp_drops):
        if isinstance(group, Mapping):
            drop_total += sum(int(v or 0) for v in group.values())
    if drop_total:
        return _check(
            "warn",
            summary="AEC bridge counters show drops or reference starvation since process start.",
            observed=observed,
        )
    return _check("pass", summary="AEC bridge counters are clean.", observed=observed)


def profile_runtime_ready(checks: Mapping[str, artifacts.JsonValue]) -> bool:
    required = (
        "runtime_profile",
        "mic_detected",
        "runtime_env",
        "service_state",
        "dac_reference",
    )
    for name in required:
        check = checks.get(name)
        if not isinstance(check, Mapping) or check.get("status") != "pass":
            return False
    return True
