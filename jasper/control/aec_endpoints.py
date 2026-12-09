# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""AEC and wake-threshold helpers behind jasper-control endpoints."""
from __future__ import annotations

import contextlib
import math
import os
import threading
import time
from typing import Any, Iterator


from ..chip_aec import record as commission_record
from ..aec.bridge_telemetry import read_bridge_stats
from jasper.service_state.aec_ready import read_aec_bridge_ready
from jasper.runtime_config.audio_profile_state import (
    PROFILE_DIRECT_MIC,
    PROFILE_XVF_CHIP_AEC,
    audio_profile_status,
    probe_xvf_mic,
    runtime_env_from_mapping,
)
from jasper.platform.atomic_io import read_json_mapping
from jasper.runtime.audio_input_view import build_microphone_settings_view
from jasper.platform.env_file import read_env_file
from jasper.platform.env_load import env_file_path
from jasper.audio_routes.usb_mic import (
    build_usb_mic_status,
    read_usb_mic_leg,
    usb_mic_leg_choices,
)
from jasper.service_state.wake_models import WAKE_MODEL_FILE, read_wake_threshold
from jasper.platform import env_load, systemd_probe
from jasper.service_state import wake_models
from ..mics import xvf3800
from jasper.platform.paths import XVF_FIRMWARE_UPDATE_STATE_PATH


_WAKE_MODEL_FILE = WAKE_MODEL_FILE
_XVF_FIRMWARE_UPDATE_STATE_FILE = XVF_FIRMWARE_UPDATE_STATE_PATH
XVF_FIRMWARE_UPDATE_SERVICE = "jasper-xvf-firmware-update.service"
AEC_COMMISSION_SERVICE = "jasper-aec-commission.service"
AEC_BRIDGE_SERVICE = "jasper-aec-bridge.service"
# /aec is polled every 3 s; a wedged manager must not hold a worker.
_PROBE_TIMEOUT_SEC = 2.0
_AEC_BRIDGE_STATS_FRESH_SECONDS = 3.0


_probe_memo = threading.local()


@contextlib.contextmanager
def _batched_unit_probes(*units: str) -> Iterator[None]:
    """Answer several is-active probes with ONE systemctl invocation.

    /aec is polled every 3 s and asks about three units; one spawn answers all
    of them. The per-unit probe functions below stay the patchable seams —
    they consult this memo only when it holds their unit, and a unit the batch
    could not resolve falls back to the per-unit spawn.
    """
    states = systemd_probe.unit_states(units, timeout=_PROBE_TIMEOUT_SEC)
    _probe_memo.states = {
        unit: state
        for unit, state in states.items()
        if state != systemd_probe.UNKNOWN
    }
    try:
        yield
    finally:
        _probe_memo.states = {}


def _memoized_unit_state(unit: str) -> str | None:
    return getattr(_probe_memo, "states", {}).get(unit)


def _aec_bridge_active() -> bool:
    """True if jasper-aec-bridge.service is currently active."""
    state = _memoized_unit_state(AEC_BRIDGE_SERVICE)
    if state is not None:
        return systemd_probe.state_is_live(state, activating_is_live=False)
    return systemd_probe.unit_active(
        AEC_BRIDGE_SERVICE,
        timeout=_PROBE_TIMEOUT_SEC,
        activating_is_live=False,
    )


def unit_active(unit: str) -> bool:
    """Whether a foreground maintenance unit is live or starting.

    ``systemctl is-active`` reports a long-running ``Type=oneshot`` as
    ``activating`` until its foreground command exits. Callers use this as
    job-liveness truth, so treating only ``active`` as live would make a
    real multi-minute install/update/measurement look interrupted.
    """
    state = _memoized_unit_state(unit)
    if state is not None:
        return systemd_probe.state_is_live(state, activating_is_live=True)
    return systemd_probe.unit_active(
        unit, timeout=_PROBE_TIMEOUT_SEC, activating_is_live=True,
    )


def _read_xvf_firmware_update_state() -> dict[str, Any]:
    return read_json_mapping(_XVF_FIRMWARE_UPDATE_STATE_FILE) or {}


def _commission_status() -> dict[str, Any]:
    """The /aec `commission` object: live job truth + last-run verdict.

    `state`/`detail` come from the commissioner's persisted outcome record
    (empty strings before the first run), so a failed run's reason survives
    for the wake page instead of dying in the journal."""
    last = commission_record.read(commission_record.OUTCOME_PATH)
    outcome = last if last is not None else commission_record.CommissionOutcome()
    return outcome.to_public(running=unit_active(AEC_COMMISSION_SERVICE))


def _xvf_firmware_update_status() -> dict[str, Any]:
    try:
        profile = xvf3800.detect_runtime_profile()
        return xvf3800.firmware_update_status(
            profile,
            service_active=unit_active(XVF_FIRMWARE_UPDATE_SERVICE),
            last_update=_read_xvf_firmware_update_state(),
        )
    except (ImportError, OSError, RuntimeError, ValueError) as exc:
        return {
            "schema_version": 1,
            "state": "unknown",
            "required": False,
            "updating": False,
            "title": "Microphone firmware status unavailable",
            "detail": str(exc),
            "current": {},
            "target": None,
            "last_update": _read_xvf_firmware_update_state(),
            "action": {
                "enabled": False,
                "label": "Download and update firmware",
                "danger": True,
            },
        }


def fresh_jasper_env() -> dict[str, str]:
    """Fresh view of /etc/jasper/jasper.env.

    jasper-control is long-lived while the AEC reconciler mutates this
    file when mic mode changes, so `os.environ` can be stale. Status
    surfaces should prefer the file and fall back to process env only for
    keys absent from the file.
    """
    return env_load.parse_env_file(env_file_path())


def _read_wake_word_status() -> dict[str, Any]:
    """Wake model label for the /assistant/wake/ status card."""
    state = read_env_file(_WAKE_MODEL_FILE)
    model = (state.get("JASPER_WAKE_MODEL") or "").strip()
    if not model:
        model = os.environ.get("JASPER_WAKE_MODEL", "").strip() or "hey_jarvis"
    entry = wake_models.by_model(model)
    return {
        "model": model,
        "label": entry.label if entry else model,
        "pronunciation": entry.pronunciation if entry else "",
        "custom": entry is None,
    }


def aec_full_status() -> dict:
    with _batched_unit_probes(
        AEC_BRIDGE_SERVICE,
        XVF_FIRMWARE_UPDATE_SERVICE,
        AEC_COMMISSION_SERVICE,
    ):
        return _build_aec_full_status()


def _build_aec_full_status() -> dict:
    """JSON shape returned by GET /aec — the single source of truth
    for the /assistant/wake/ page's detection card: the observed mic, bridge
    and chip-AEC state.

    `legs.chip_aec.available` says whether the detected XVF has a validated
    chip beam plan; the page shows its alignment controls only then."""
    bridge_active = _aec_bridge_active()
    env = fresh_jasper_env()
    runtime = runtime_env_from_mapping(env, process_env=os.environ)
    mic_probe = probe_xvf_mic()
    profile_status = audio_profile_status(
        runtime,
        bridge_active=bridge_active,
        mic=mic_probe,
    )
    active_profile = str(profile_status["audio_profile"].get("active") or "")
    payload = {
        "bridge_active": bridge_active,
        # The reconciler's published verdict, which is what admits the bridge's
        # next start (jasper-aec-bridge.service's ConditionPathExists). Read
        # fresh per call: `ready:false` with `bridge_active:false` is "no
        # reconcile pass has admitted the bridge", a different diagnosis from a
        # bridge that was admitted and died.
        "bridge_ready": read_aec_bridge_ready().as_dict(),
        "bridge_role": (
            "chip_aec_carrier" if active_profile == PROFILE_XVF_CHIP_AEC
            else "off" if active_profile == PROFILE_DIRECT_MIC
            else "pending"
        ),
        "legs": {
            "chip_aec": {
                "configured": active_profile == PROFILE_XVF_CHIP_AEC,
                "available": mic_probe.chip_aec_supported,
            },
        },
        "threshold": read_wake_threshold(),
        "wake_word": _read_wake_word_status(),
        "audio_profile": profile_status["audio_profile"],
        "microphone": profile_status["microphone"],
        "firmware_update": _xvf_firmware_update_status(),
        "commission": _commission_status(),
    }
    usb_mic = build_usb_mic_status(payload)
    usb_mic["source_selection"] = _usb_mic_source_selection(
        env,
        bridge_active=bridge_active,
    )
    payload["usb_mic"] = usb_mic
    payload["mic_settings"] = build_microphone_settings_view(payload)
    return payload


def _fresh_bridge_usb_mic_source(
    *,
    bridge_active: bool,
    now: float | None = None,
) -> dict[str, Any] | None:
    """Return only an authoritative, fresh bridge-applied source.

    Persisted intent changes before the non-blocking bridge restart completes,
    so status must never present the request as applied. The bridge stats file
    is the runtime authority; missing, stale, malformed, or inactive state has
    no applied answer.
    """

    if not bridge_active:
        return None
    payload = read_bridge_stats()
    if payload is None:
        return None
    try:
        updated = float(payload.get("updated_epoch_sec"))
    except (TypeError, ValueError):
        return None
    age = (time.time() if now is None else now) - updated
    if not math.isfinite(updated) or age < 0 or age > _AEC_BRIDGE_STATS_FRESH_SECONDS:
        return None
    active_plan = payload.get("active_capture_plan")
    if not isinstance(active_plan, dict):
        return None
    source = active_plan.get("usb_mic_source")
    if not isinstance(source, dict):
        return None
    mode = str(source.get("mode") or "").strip()
    leg = str(source.get("leg") or "").strip()
    selection = str(source.get("selection") or "").strip()
    if not selection or not mode or not leg:
        return None
    return {
        "selection": selection,
        "mode": mode,
        "leg": leg,
        "fallback_active": bool(source.get("fallback_active")),
    }


def _usb_mic_effective_label(
    source: dict[str, Any],
    choices: list[dict[str, Any]],
) -> str:
    """Name the physical source proved by fresh bridge stats.

    ``selection`` is persisted intent and can stay on a beam the bridge falls
    back from. The applied label must therefore come from the physical
    ``leg``, never from selection alone.
    """

    leg = source["leg"]
    physical_choice = next(
        (
            choice
            for choice in choices
            if isinstance(choice, dict) and choice.get("value") == leg
        ),
        None,
    )
    if physical_choice is not None:
        return str(physical_choice.get("label") or leg)
    return leg


def _usb_mic_source_selection(
    env: dict[str, str],
    *,
    bridge_active: bool,
    now: float | None = None,
) -> dict[str, Any]:
    """Build requested/available/applied computer-mic source status."""

    requested = read_usb_mic_leg()
    choices = usb_mic_leg_choices(env)
    applied_source = _fresh_bridge_usb_mic_source(
        bridge_active=bridge_active,
        now=now,
    )
    applied: dict[str, Any] | None = None
    if applied_source is not None:
        applied_value = applied_source["selection"]
        mode = applied_source["mode"]
        leg = applied_source["leg"]
        choice = next(
            (
                candidate
                for candidate in choices
                if candidate.get("value") == applied_value
            ),
            None,
        )
        applied = {
            "value": applied_value,
            "label": (
                str(choice.get("label") or applied_value)
                if choice is not None
                else applied_value
            ),
            "mode": mode,
            "leg": leg,
            "effective_label": _usb_mic_effective_label(
                applied_source,
                choices,
            ),
            "fallback_active": bool(applied_source.get("fallback_active")),
        }
    return {
        "requested": requested,
        "choices": choices,
        "applied": applied,
    }
