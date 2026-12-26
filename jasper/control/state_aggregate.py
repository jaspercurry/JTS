# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""State aggregation helpers for jasper-control."""
from __future__ import annotations

import asyncio
import contextvars
import logging
import math
import time
from concurrent.futures import ThreadPoolExecutor
from collections.abc import Mapping
from dataclasses import asdict
from typing import Any, Callable, Sequence, TypeVar

from ..accessories import status as accessory_status
from jasper.active_speaker.rear.audition import audition_summary
from jasper.platform.json_fields import as_mapping
from jasper.output.classify import load_state as load_output_hardware_state
from jasper.active_speaker.tune.apply.status import read_active_speaker_setup_status
from jasper.platform.log_event import log_event
from ..identity.speaker_name import read_state as _read_speaker_name_state
from ..platform import wire
from ..platform.status_socket import FANIN_STATUS_SOCKET, OUTPUTD_STATUS_SOCKET
from jasper.volume.volume_persistence import VolumePersistence, configured_path as volume_state_path
from jasper.volume.volume_state import VolumeState
from . import (
    debug_control,
    grouping_supervisor,
    ha_status_cache,
    reboot_record,
    shairport_supervisor,
    system_supervisor,
)
from jasper.measurement_window import hold as measurement_hold
from ..platform import park_record
from ..platform.uds import local_status_json, mux_socket_command, voice_socket_command

logger = logging.getLogger(__name__)
_T = TypeVar("_T")

# Per-probe ceiling for the CamillaDSP probe: a wedged-but-listening DSP (TCP
# accepted, websocket read stalled) would otherwise spend the whole aggregate
# budget and fail the payload. On timeout only its section goes all-None. The
# sibling probes bound themselves (voice 2 s, mux 1 s, fan-in/outputd 2 s).
_CAMILLA_PROBE_TIMEOUT_SEC = 2.0

# Bump when the key sets pinned in tests/test_wire_contracts.py change shape,
# so a consumer can branch on the number instead of probing for keys.
STATE_SCHEMA_VERSION = 8

# One deadline for the whole payload: the daemon fan-out and every section
# read spend from it. NOT a latency control: it converts a hang into a bounded,
# logged failure, so /state never parks the bounded-worker control plane.
_STATE_AGGREGATE_BUDGET_SEC = 20.0

#: Deadline for the payload in flight; None means untimed. Retire it, the
#: pool below and _remaining() together if every section read stops blocking.
_STATE_DEADLINE: contextvars.ContextVar[float | None] = contextvars.ContextVar(
    "jasper_state_deadline", default=None,
)

#: NOT the loop's default executor: asyncio.run joins that one at teardown, so
#: a wedged section read would hang the compute this deadline bounds. Threads
#: start on demand; max_workers caps what wedged reads can strand.
_STATE_READ_POOL = ThreadPoolExecutor(
    max_workers=4, thread_name_prefix="jasper-state-read",
)


def _remaining(deadline: float | None) -> float | None:
    """Seconds left on `deadline`, floored at zero; None when untimed."""
    return None if deadline is None else max(0.0, deadline - time.monotonic())


_VOICE_STATUS_DIRECT_KEYS = (
    "endpointer",
    "last_turn_ms",
    "turn_event_id",
    "wake_event_store",
    "input_audio",
    "spend_allowed",
    "usage_tracking_degraded",
    "connection_paused",
    "connection_error",
    "mic_muted",
    "measurement_active",
    "duck_active",
    "music_dbfs",
    "last_wake_at",
    "idle_rms_dbfs",
    "input_last_above_floor_at",
    "wake_legs",
    "push_to_talk_only",
    "tool_packs",
    "silent_responses_session",
    "turns_pre_response_capped",
)
_VOICE_STATUS_NESTED_FIELDS = {
    "last_at": "barge_in_last_at",
    "count_session": "barge_in_count_session",
    "last_leg": "barge_in_last_leg",
}
_VOICE_STATUS_PUBLISHED_KEYS = (
    frozenset(_VOICE_STATUS_DIRECT_KEYS)
    | frozenset(_VOICE_STATUS_NESTED_FIELDS.values())
    | {"push_to_talk"}
)
#: Not pulled through into `/state.voice`: either internal to the daemon, or
#: published at the TOP level of `/state` instead (`cues`).
_VOICE_STATUS_WITHHELD_KEYS = frozenset({
    "state",
    "input_ended",
    "assistant_output",
    "active_manual_mic_source",
    "cues",
})


def active_speaker_output_safety_snapshot(
    airplay_health: dict[str, Any] | None,
) -> dict[str, Any]:
    """The landing-page speaker-output safety state."""

    current = airplay_health.get("current") if isinstance(airplay_health, dict) else {}
    camilla = current.get("camilla") if isinstance(current, dict) else {}
    raw_path = camilla.get("config_path") if isinstance(camilla, dict) else None
    config_path = str(raw_path or "")
    setup = read_active_speaker_setup_status(
        active_config_path=config_path or None,
        include_diagnostics=False,
    )
    return {
        **setup,
        "safety_muted": not bool(setup.get("volume_allowed")),
    }


def outputd_section(status: Mapping[str, Any] | None) -> Mapping[str, Any] | None:
    """jasper-outputd's STATUS body as every operator surface publishes it.

    The chip-reference writer's per-write ring is dropped (~25 KB of every
    response); its one consumer, jasper-aec-init, reads it off the socket
    directly. One shaper for /state and /system/snapshot (ADR-0233 rule 1).
    """
    if isinstance(status, dict):
        writer = status.get("reference_outputs", {})
        writer = writer.get("chip_ref_writer") if isinstance(writer, dict) else None
        if isinstance(writer, dict):
            writer.pop("recent_writes", None)
    return status


async def outputd_status(
    *,
    local_status_json: Callable[..., Any] = local_status_json,
) -> Mapping[str, Any] | None:
    """jasper-outputd's STATUS body; None when its socket is missing, because
    jasper-doctor owns the actionable failure."""
    return outputd_section(await local_status_json(OUTPUTD_STATUS_SOCKET))


async def _soft_read(
    section: str,
    reader: Callable[[], _T],
    *,
    exc: tuple[type[BaseException], ...] = (Exception,),
) -> _T | None:
    """One /state section read, off the loop and inside the payload deadline.

    None is the section's "unavailable": the reader raised, or the deadline
    passed first. A timed-out reader keeps running in its worker. The timeout
    clause must precede ``exc``: TimeoutError is an OSError subclass, which
    several callers pass.
    """
    loop = asyncio.get_running_loop()
    try:
        return await asyncio.wait_for(
            loop.run_in_executor(_STATE_READ_POOL, reader),
            _remaining(_STATE_DEADLINE.get()),
        )
    except asyncio.TimeoutError:
        log_event(
            logger, "state.section_timeout", section=section,
            level=logging.WARNING,
        )
        return None
    except exc:
        logger.exception("/state %s section read failed", section)
        return None


def _read_listening_level() -> int | None:
    record = VolumePersistence(volume_state_path()).load()
    return None if record is None else VolumeState.from_record(record).effective_percent


def _read_output_hardware() -> dict[str, Any] | None:
    hardware = load_output_hardware_state()
    return hardware.to_dict() if hardware is not None else None


def _round_db(value: float | None) -> float | None:
    if value is None:
        return None
    value = float(value)
    if not math.isfinite(value):
        return None
    return round(value, 2)


def _round_levels(levels: Sequence[float] | None) -> list[float | None] | None:
    """Every channel the running graph carries, not just the front pair: an
    active-crossover box plays four or more physical outputs."""
    if levels is None:
        return None
    return [_round_db(v) for v in levels]


async def _camilla_status(*, host: str, port: int) -> dict[str, Any]:
    from jasper.camilla.client import CamillaController  # lazy: test patch boundary (tests/test_control_server_system.py)

    status: dict[str, Any] = {
        "main_volume_db": None,
        "playback_rms_dbfs": None,
        "playback_peak_dbfs": None,
        "clipped_samples": None,
        "active_config_path": None,
    }

    async def _no_config_path() -> None:
        return None

    try:
        cam = CamillaController(host=host, port=port)
        config_path_probe = (
            cam.get_config_file_path(best_effort=True)
            if hasattr(cam, "get_config_file_path")
            else _no_config_path()
        )
        vol, rms, peak, clipped, active_config_path = await asyncio.wait_for(
            asyncio.gather(
                cam.get_volume_db(best_effort=True),
                cam.get_playback_rms_all(best_effort=True),
                cam.get_playback_peak_all(best_effort=True),
                cam.get_clipped_samples(best_effort=True),
                config_path_probe,
            ),
            timeout=_CAMILLA_PROBE_TIMEOUT_SEC,
        )
        status["main_volume_db"] = _round_db(vol)
        status["playback_rms_dbfs"] = _round_levels(rms)
        status["playback_peak_dbfs"] = _round_levels(peak)
        status["clipped_samples"] = clipped
        status["active_config_path"] = active_config_path
        return status
    except Exception as exc:  # noqa: BLE001
        log_event(
            logger,
            "state.camilla_probe_failed",
            error=exc,
            level=logging.DEBUG,
        )
        return status


async def _voice_status(cmd: Callable[..., Any], socket_path: str) -> dict | None:
    try:
        return await cmd(socket_path, wire.STATUS, timeout=2.0)
    except (OSError, RuntimeError):
        return None


def ha_status(snapshot: Callable[[], dict[str, Any]]) -> dict:
    """HA status for /system/snapshot. The cache reads the wizard env file fresh,
    so a save shows without restarting jasper-control."""
    try:
        return snapshot()
    except Exception:  # noqa: BLE001
        logger.exception("home assistant state snapshot failed")
        return ha_status_cache.failed_status()


async def _mux_status(cmd: Callable[..., Any]) -> dict | None:
    try:
        return await cmd(wire.STATUS, timeout=1.0)
    except (OSError, RuntimeError, ValueError):
        return None


def speaker_name_section() -> dict[str, Any]:
    """The display-name record every operator surface publishes.

    Named fields rather than the dataclass's ``__dict__``, so a new field
    reaches a surface by decision (ADR-0233 rule 1).
    """
    state = _read_speaker_name_state()
    return {"name": state.name, "room": state.room, "source": state.source}


async def get_state(
    *,
    camilla_host: str,
    camilla_port: int,
    voice_socket_path: str,
    voice_socket_command: Callable[..., Any] = voice_socket_command,
    mux_socket_command: Callable[..., Any] = mux_socket_command,
    local_status_json: Callable[..., Any] = local_status_json,
    audio_health_snapshot: Callable[[], dict[str, Any] | None] | None = None,
) -> dict[str, Any]:
    """Build the whole GET /state payload.

    Every key is this daemon's own posture (ADR-0270): its in-process holds, its
    live CamillaDSP probe, and the daemon STATUS bodies it passes through. Any
    other fact a consumer reads from the module that owns it.

    Each section fails soft: null for a daemon that is unreachable or a read
    that outlives the deadline.
    """
    from datetime import datetime, timezone

    from ..voice.provider_state import (  # lazy: import cost, jasper.voice.* stays off control startup; test patch boundary (tests/test_wire_contracts.py)
        read_active_provider_state,
        read_barge_in_enabled,
    )

    # Fresh on every call: a provider switch restarts jasper-voice, not
    # jasper-control, so os.environ here would show a stale provider. ("", None)
    # when unconfigured; never a guessed default.
    active_provider = read_active_provider_state()

    deadline = time.monotonic() + _STATE_AGGREGATE_BUDGET_SEC
    _STATE_DEADLINE.set(deadline)

    try:
        gathered = await asyncio.wait_for(
            asyncio.gather(
                _camilla_status(host=camilla_host, port=camilla_port),
                _voice_status(voice_socket_command, voice_socket_path),
                local_status_json(FANIN_STATUS_SOCKET),
                outputd_status(local_status_json=local_status_json),
                _mux_status(mux_socket_command),
            ),
            timeout=_remaining(deadline),
        )
    except asyncio.TimeoutError:
        # A probe blew past its own ceiling; the handler turns this into a 502.
        log_event(
            logger,
            "state.aggregate_timeout",
            budget_sec=_STATE_AGGREGATE_BUDGET_SEC,
            level=logging.WARNING,
        )
        raise
    camilla, voice, fanin, outputd, mux = gathered
    voice_status = voice or {}

    # Together, so the reads share the pool instead of spending the deadline one
    # after the other.
    listening_level, audio_health, output_hardware_state = await asyncio.gather(
        _soft_read("volume", _read_listening_level, exc=(OSError, ValueError)),
        _soft_read("audio_health", audio_health_snapshot or (lambda: None)),
        _soft_read("output_hardware", _read_output_hardware),
    )

    from jasper.voice.mic_presence import read_mic_presence  # lazy: import cost, jasper.voice.* stays off control startup

    mic_presence = read_mic_presence()
    counts = park_record.recovery_counts()
    return {
        "schema_version": STATE_SCHEMA_VERSION,
        "ts": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ"),
        "voice": {
            "provider": active_provider.provider,
            "provider_status": active_provider.status,
            "provider_error": active_provider.detail or None,
            "session_active": voice_status.get("state") == "SESSION",
            **{key: voice_status.get(key) for key in _VOICE_STATUS_DIRECT_KEYS},
            # The running daemon's view, since only what it opened can carry
            # a hold. Parked, the published files still show a registered
            # remote and why it is not armed (ADR-0372).
            "push_to_talk": (
                voice_status.get("push_to_talk") if voice is not None
                else accessory_status.mic_readiness(mic_presence.accessory_sources)
            ),
            "barge_in": {
                "enabled": (
                    read_barge_in_enabled(active_provider.provider)
                    if active_provider.provider else False
                ),
                **{
                    field: voice_status.get(status_key)
                    for field, status_key in _VOICE_STATUS_NESTED_FIELDS.items()
                },
            },
            "reachable": voice is not None,
            # Disambiguates reachable:false: true means the AEC reconciler
            # parked voice for a missing microphone. The rich record is
            # jasper.voice.mic_presence's (ADR-0270).
            "parked_no_mic": mic_presence.parked,
        },
        "audio": {
            "main_volume_db": camilla["main_volume_db"],
            "listening_level_percent": listening_level,
            "playback_rms_dbfs": camilla["playback_rms_dbfs"],
            "playback_peak_dbfs": camilla["playback_peak_dbfs"],
            "clipped_samples": camilla["clipped_samples"],
            "camilla_active_config_path": camilla["active_config_path"],
            "speaker_audition": audition_summary(),
            "output_hardware": output_hardware_state,
        },
        # Mux decides which source plays (ADR-0150); null when it did not
        # answer. A voice session is `voice.session_active`.
        "active_source": as_mapping(mux).get("active_source"),
        # Fan-in's STATUS verbatim; null when the daemon or socket is unavailable.
        "fanin": fanin,
        "outputd": outputd,
        "source_selection": mux,
        # The supervisors' snapshots, plus the open parks, the recovery counts and
        # the cause of the last boot (ADR-0487 decision 9).
        "resilience": {
            "open_parks": [asdict(park) for park in park_record.open_parks()],
            "counts": None if counts is None else asdict(counts),
            "last_boot": asdict(reboot_record.read_last_boot()),
            "shairport": shairport_supervisor.snapshot(),
            # `{"enabled": False}` on a speaker that is not a bond member.
            "grouping_supervisor": grouping_supervisor.snapshot(),
            # Probes every 30 s; clean-reboots after 3 consecutive failures, at
            # most once per 24 h.
            "system_supervisor": system_supervisor.snapshot(),
        },
        "debug": debug_control.snapshot(),
        # AudioCueManager.snapshot() verbatim; never the cue/dynamic text.
        "cues": voice_status.get("cues"),
        # An in-memory read of this process's own self-expiring copy. `held_for_s`
        # is what jasper-doctor's check_measurement_hold reads: `expires_in_s`
        # resets on every renewal, so it can never reveal a stuck hold.
        "measurement": measurement_hold.snapshot(),
        # The normalized health contract /system/snapshot renders; null when this
        # daemon runs no sampler. A consumer ages its own `sampled_at`, not this
        # response.
        "audio_health": audio_health,
    }
