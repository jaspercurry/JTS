# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""jasper-doctor checks — wake domain."""
from __future__ import annotations

import time
from pathlib import Path
from ...voice.config import Config, local_mic_present_from_env
from jasper.platform.json_fields import sha256_file
from jasper.service_state.openwakeword_guard import ensure_openwakeword_import_safe
from ._evidence import evidence
from ._registry import doctor_check
from ._shared import CheckResult

# Warn threshold: a box can sit idle overnight, so under a day is not stale.
WAKE_RECENCY_STALE_SEC = 24 * 60 * 60  # seconds

# Machine-stable codes naming which branch of a wake check produced a result
# (AGENTS.md: tests pin status + reason, never detail prose).
REASON_MODELS_DIR_MISSING = "models_dir_missing"
REASON_REQUIRED_ASSET_MISSING = "required_asset_missing"
REASON_REQUIRED_ASSET_HASH_MISMATCH = "required_asset_hash_mismatch"
REASON_ACTIVE_MODEL_MISSING = "active_model_missing"
REASON_ACTIVE_MODEL_HASH_MISMATCH = "active_model_hash_mismatch"
REASON_MODEL_CHECK_CRASHED = "model_check_crashed"

REASON_WAKE_LEG_PUSH_TO_TALK_ONLY = "wake_leg_push_to_talk_only"
REASON_WAKE_LEG_UNKNOWN = "wake_leg_unknown"
REASON_WAKE_LEG_NOT_ARMED = "wake_leg_not_armed"
REASON_WAKE_LEG_ARMED = "wake_leg_armed"

REASON_WAKE_RECENCY_STALE = "wake_recency_stale"
REASON_WAKE_RECENCY_FRESH = "wake_recency_fresh"
REASON_WAKE_RECENCY_NO_WAKE_SINCE_START = "wake_recency_no_wake_since_start"
REASON_WAKE_RECENCY_UNKNOWN = "wake_recency_unknown"

@doctor_check(label="openWakeWord models", needs_cfg=True, probe=True)
def check_openwakeword_model(cfg: Config) -> CheckResult:
    # Must precede the openwakeword import; see jasper/service_state/openwakeword_guard.py.
    # jasper-doctor never imports jasper.service_state.wake, so without this the check pays
    # the full scikit-learn cost on every run.
    ensure_openwakeword_import_safe()
    try:
        import openwakeword
        from jasper.service_state.wake_models import (
            by_model,
            openwakeword_assets,
            required_openwakeword_assets,
        )
        pkg_dir = Path(openwakeword.__file__).parent
        models_dir = pkg_dir / "resources" / "models"
        if not models_dir.exists():
            return CheckResult(
                "openWakeWord models", "fail",
                f"{models_dir} missing — re-run deploy/install.sh to stage "
                "JTS's hash-checked OpenWakeWord ONNX assets.",
                reason=REASON_MODELS_DIR_MISSING,
            )
        missing_assets: list[str] = []
        mismatched_assets: list[str] = []
        for asset in required_openwakeword_assets():
            path = models_dir / asset.filename
            if not path.is_file() or path.stat().st_size <= 0:
                missing_assets.append(asset.filename)
                continue
            if sha256_file(path) != asset.download_sha256:
                mismatched_assets.append(asset.filename)
        if missing_assets:
            return CheckResult(
                "openWakeWord models", "fail",
                "missing package assets: "
                f"{', '.join(sorted(missing_assets))}; re-run deploy/install.sh",
                reason=REASON_REQUIRED_ASSET_MISSING,
            )
        if mismatched_assets:
            return CheckResult(
                "openWakeWord models", "fail",
                "package asset hash mismatch: "
                f"{', '.join(sorted(mismatched_assets))}; re-run deploy/install.sh",
                reason=REASON_REQUIRED_ASSET_HASH_MISMATCH,
            )
        wake_model = Path(cfg.wake_model)
        if wake_model.is_absolute():
            candidates = [wake_model] if wake_model.is_file() else []
        else:
            candidates = list(models_dir.glob(f"{cfg.wake_model}*.onnx")) + list(
                models_dir.glob(f"{cfg.wake_model}*.tflite")
            )
        if not candidates:
            if wake_model.is_absolute():
                return CheckResult(
                    "openWakeWord models", "fail",
                    f"active wake model path missing: {wake_model}; "
                    "restore the custom model or choose a registered model in /assistant/wake/",
                    reason=REASON_ACTIVE_MODEL_MISSING,
                )
            return CheckResult(
                "openWakeWord models", "fail",
                f"active wake model '{cfg.wake_model}' has no file in "
                f"{models_dir}; re-run deploy/install.sh",
                reason=REASON_ACTIVE_MODEL_MISSING,
            )
        active_candidate = candidates[0]
        expected_model_sha: str | None = None
        active_entry = by_model(cfg.wake_model)
        if active_entry is not None and active_entry.download_sha256:
            expected_model_sha = active_entry.download_sha256
        elif not wake_model.is_absolute():
            active_key = (
                active_entry.key
                if active_entry is not None and active_entry.bundled
                else cfg.wake_model
            )
            for asset in openwakeword_assets():
                if (
                    getattr(asset, "key", None) == active_key
                    and active_candidate.name == asset.filename
                ):
                    expected_model_sha = asset.download_sha256
                    break
        if (
            expected_model_sha is not None
            and sha256_file(active_candidate) != expected_model_sha
        ):
            return CheckResult(
                "openWakeWord models", "fail",
                "active wake model hash mismatch: "
                f"{active_candidate.name}; re-run deploy/install.sh",
                reason=REASON_ACTIVE_MODEL_HASH_MISMATCH,
            )
        return CheckResult(
            "openWakeWord models", "ok",
            f"{cfg.wake_model} → {active_candidate.name}",
        )
    except Exception as e:  # noqa: BLE001
        return CheckResult(
            "openWakeWord models", "fail", str(e), reason=REASON_MODEL_CHECK_CRASHED,
        )

def _voice_state() -> "dict | None":
    """/state.voice, or None if jasper-control is unreachable/absent."""
    payload = evidence.control_state().payload
    voice = payload.get("voice") if isinstance(payload, dict) else None
    return voice if isinstance(voice, dict) else None

def _voice_wake_legs_runtime() -> "set[str] | None":
    """Wake-leg tokens jasper-voice actually opened, from jasper-control's
    /state.voice.wake_legs. None when jasper-control is unreachable or the
    field is absent (voice down) — callers treat None as "can't tell", not
    "no legs"."""
    voice = _voice_state()
    if voice is None:
        return None
    legs = voice.get("wake_legs")
    if not isinstance(legs, list):
        return None
    return {str(t) for t in legs}

def _push_to_talk_only_speaker() -> bool:
    """This box has no microphone of its own but a push-to-talk accessory —
    the one shape where jasper-voice arms ZERO wake legs deliberately.

    Reads the same two published facts ``configured_wake_legs``
    (jasper/voice/wake_detect.py) reads — the AEC reconciler's
    ``JASPER_LOCAL_MIC_PRESENT`` tri-state and the accessory owner's
    published source file — but fresh on every call rather than from the
    daemon's process-start ``Config`` snapshot, which is why this still
    works when jasper-voice is down.

    Only an explicit "no local mic" counts. ``unknown`` (a custom
    ``JASPER_MIC_DEVICE`` the reconciler declines to resolve) and an absent
    key mean the daemon still plans its wake leg, so an empty armed set
    there is a real fault and must still warn.
    """
    if local_mic_present_from_env() is not False:
        return False
    # The accessory half comes from its owner's published file, read fresh —
    # never os.environ, per jasper.audio_control.mic_presence. mic_presence() never raises.
    return evidence.mic_presence().accessory_present

def _push_to_talk_only_skip(name: str) -> CheckResult:
    return CheckResult(
        name, "skipped",
        "no local microphone and a push-to-talk accessory is paired; "
        "jasper-voice arms no wake leg on this speaker and every turn is "
        "opened by the remote's button",
        reason=REASON_WAKE_LEG_PUSH_TO_TALK_ONLY,
    )

def _assess_wake_leg(
    armed_runtime: "set[str] | None", *, push_to_talk_only: bool = False,
) -> CheckResult:
    """Whether jasper-voice armed its one wake leg, "on". Pure — the armed
    set is passed in; None means the daemon is unreachable."""
    if push_to_talk_only:
        return _push_to_talk_only_skip("Wake leg")
    if armed_runtime is None:
        return CheckResult(
            "Wake leg", "skipped",
            "voice unreachable; can't tell whether the wake leg is armed",
            reason=REASON_WAKE_LEG_UNKNOWN,
        )
    if "on" not in armed_runtime:
        return CheckResult(
            "Wake leg", "warn",
            "jasper-voice is up but did not arm its wake leg; it cannot "
            "hear the wake word",
            reason=REASON_WAKE_LEG_NOT_ARMED,
        )
    return CheckResult(
        "Wake leg", "ok", "armed", reason=REASON_WAKE_LEG_ARMED,
    )

@doctor_check()
def check_wake_leg_armed() -> CheckResult:
    """Reports whether jasper-voice armed its wake leg; check_aec_bridge_running
    reports the bridge that feeds it. Skips on a push-to-talk-only speaker,
    which arms no leg by design."""
    push_to_talk_only = _push_to_talk_only_speaker()
    return _assess_wake_leg(
        None if push_to_talk_only else _voice_wake_legs_runtime(),
        push_to_talk_only=push_to_talk_only,
    )

@doctor_check()
def check_wake_recency() -> CheckResult:
    """Warns after WAKE_RECENCY_STALE_SEC of silence; unreachable voice is not a false stale."""
    if _push_to_talk_only_speaker():
        return _push_to_talk_only_skip("Wake recency")
    voice = _voice_state()
    if voice is None or not voice.get("reachable"):
        return CheckResult(
            "Wake recency", "skipped",
            "voice unreachable; can't tell when it last heard a wake word",
            reason=REASON_WAKE_RECENCY_UNKNOWN)
    last_wake_at = voice.get("last_wake_at")
    if last_wake_at is None:
        return CheckResult(
            "Wake recency", "ok", "no wake word heard since daemon start",
            reason=REASON_WAKE_RECENCY_NO_WAKE_SINCE_START)
    age = max(0.0, time.time() - last_wake_at)
    if age > WAKE_RECENCY_STALE_SEC:
        return CheckResult(
            "Wake recency", "warn",
            f"no wake word heard in over {WAKE_RECENCY_STALE_SEC // 3600} h",
            reason=REASON_WAKE_RECENCY_STALE)
    return CheckResult(
        "Wake recency", "ok", f"last wake {age / 60:.0f} min ago",
        reason=REASON_WAKE_RECENCY_FRESH)
