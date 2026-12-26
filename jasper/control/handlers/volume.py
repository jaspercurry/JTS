# SPDX-FileCopyrightText: 2026 Jasper Curry
#
# SPDX-License-Identifier: Apache-2.0

"""HTTP routes for the volume control-plane concern."""

from __future__ import annotations

import asyncio
import logging
import math
import threading
import time
from typing import TYPE_CHECKING, Any

from jasper.active_speaker.tune.apply.status import read_active_speaker_setup_status
from ...local_sources import status as source_status
from jasper.platform.http_json import JsonAnswer, Refused
from jasper.platform.log_event import log_event
from jasper.local_sources.music_sources import MUSIC_SOURCE_SPECS
from ...platform import wire
from ...platform.uds import mux_socket_command
from jasper.volume.volume_curve import db_to_percent, percent_to_db
from jasper.measurement_window import hold as measurement_hold
from .. import volume_ops
from ._base import ControlHandlerMixin, logger, refusing_failure
from .peering import pair_action

if TYPE_CHECKING:
    from jasper.volume.volume_state import VolumeState

SOURCE_AVAILABILITY_TTL_SEC = 10.0
SOURCE_SELECT_IDS = {spec.id.value for spec in MUSIC_SOURCE_SPECS}
_source_availability_cache: tuple[float, dict[str, Any]] | None = None
_source_availability_lock = threading.Lock()


def _augment_source_payload(payload: dict[str, Any]) -> dict[str, Any]:
    """Add on/off wizard availability to mux source status, so mux need not know
    the `/sources/` systemd/DBus toggles."""
    sources = payload.get("sources")
    if not isinstance(sources, dict):
        return payload
    global _source_availability_cache
    now = time.monotonic()
    with _source_availability_lock:
        cached = _source_availability_cache
        if cached is not None and now - cached[0] < SOURCE_AVAILABILITY_TTL_SEC:
            wizard_state = cached[1]
        else:
            wizard_state = None
    if wizard_state is None:
        try:
            fresh_state = source_status.read_source_status()
        except Exception as e:  # noqa: BLE001
            logger.debug("source availability read failed: %s", e)
            return payload
        with _source_availability_lock:
            _source_availability_cache = (now, fresh_state)
        wizard_state = fresh_state
    for spec in MUSIC_SOURCE_SPECS:
        wizard_key = spec.wizard_key
        mux_key = spec.id.value
        state = wizard_state.get(wizard_key)
        if not isinstance(state, dict):
            continue
        slot = sources.setdefault(mux_key, {})
        if isinstance(slot, dict):
            slot["available"] = bool(state.get("available", True))
            slot["enabled"] = bool(state.get("enabled", False))
    return payload


def _refuse_unready_speaker() -> None:
    """Refuse with 409 while the speaker setup blocks volume."""
    setup = read_active_speaker_setup_status(include_diagnostics=False)
    if setup.get("volume_allowed") is not True:
        raise Refused(
            setup.get("detail") or "speaker output is not ready", 409,
            active_speaker_setup=setup,
        )


async def _dispatch_transport(action: str) -> dict:
    return await volume_ops.dispatch_transport(
        action,
        spotify_router_factory=volume_ops.spotify_router_or_none,
    )


def _volume_payload(state: VolumeState) -> dict[str, Any]:
    """The coordinator's one canonical volume projection, as JSON.

    ``percent`` and ``db`` are always the effective values: a temporary mute
    reports 0 and ``restore_percent`` keeps the separate restore target, so
    no client has to infer mute.

    ``measurement`` is measurement_hold's own snapshot, so every volume
    response tells a poller whether a measurement still owns the fader.
    """
    percent = int(state.effective_percent)
    return {
        "db": round(percent_to_db(percent), 3),
        "percent": percent,
        "muted": bool(state.muted),
        "restore_percent": state.restore_percent,
        "measurement": measurement_hold.snapshot(),
    }


def _mux_command(cmd: str, *, label: str, **options: Any) -> dict[str, Any]:
    """The mux's answer to one command, with source availability added."""
    with refusing_failure(label):
        try:
            result = asyncio.run(mux_socket_command(cmd, **options))
        except (OSError, asyncio.TimeoutError) as e:
            raise Refused(f"jasper-mux unreachable: {e}", 503) from e
    return _augment_source_payload(result)


class VolumeRoutes(ControlHandlerMixin):
    @pair_action
    def _get_volume(self) -> JsonAnswer:
        with refusing_failure("get volume"):
            state = volume_ops.read_volume_state()
        return _volume_payload(state)

    def _get_source_state(self) -> JsonAnswer:
        return _mux_command(wire.STATUS, label="source STATUS")

    def _measurement_hold_decline(
        self, *, source: str, **fields: Any
    ) -> str | None:
        """Count and log one declined source-observed write. Owner or None."""
        declined = measurement_hold.record_declined_observation()
        if declined is None:
            return None
        hold_owner, first_decline = declined
        log_event(
            logger,
            "volume.observation_declined",
            source=source,
            owner=hold_owner,
            client=self.address_string(),
            level=logging.INFO if first_decline else logging.DEBUG,
            **fields,
        )
        return hold_owner

    def _refuse_authoritative_write(self, *, kind: str, **fields: Any) -> None:
        """Refuse a fader write that a measurement owns.

        The first line per hold is INFO and the rest DEBUG: a slider drag and a
        spun HID knob repeat.
        """
        refused = measurement_hold.record_refused_write()
        if refused is None:
            return
        hold_owner, first_refusal, snapshot = refused
        log_event(
            logger,
            "volume.write_refused_measurement_hold",
            kind=kind,
            owner=hold_owner,
            client=self.address_string(),
            level=logging.INFO if first_refusal else logging.DEBUG,
            **fields,
        )
        raise Refused(
            f"a measurement is in progress (owner={hold_owner})", 409,
            owner=hold_owner, measurement=snapshot,
        )

    @pair_action
    def _post_volume_adjust(self) -> JsonAnswer:
        _refuse_unready_speaker()
        body = self._read_json()
        if "delta_percent" not in body:
            raise Refused("missing delta_percent")
        try:
            delta_pct = int(body["delta_percent"])
        except (OverflowError, TypeError, ValueError):
            raise Refused("delta_percent must be an integer")
        # Either direction is refused while a measurement holds the fader; see
        # _post_volume_set.
        if measurement_hold.held():
            self._refuse_authoritative_write(kind="adjust", delta_pct=delta_pct)
        with refusing_failure("adjust volume"):
            state = asyncio.run(volume_ops.adjust(delta_pct))
        log_event(
            logger,
            "volume.adjust",
            delta_pct=delta_pct,
            new_pct=state.effective_percent,
            client=self.address_string(),
        )
        return _volume_payload(state)

    @pair_action
    def _post_volume_set(self) -> JsonAnswer:
        _refuse_unready_speaker()
        body = self._read_json()
        # Percent is the canonical listening-level unit; absolute dB is still
        # accepted.
        if "percent" in body:
            try:
                target_pct = int(body["percent"])
            except (OverflowError, TypeError, ValueError):
                raise Refused("percent must be an integer")
        elif "db" in body:
            try:
                target_db = float(body["db"])
                if not math.isfinite(target_db):
                    raise ValueError("not finite")
                target_pct = db_to_percent(target_db)
            except (OverflowError, TypeError, ValueError):
                raise Refused("db must be a number")
        else:
            raise Refused("missing db or percent")
        source_name = body.get("source")
        observation_initial = body.get("observation_initial", False)
        if not isinstance(observation_initial, bool):
            raise Refused("observation_initial must be a boolean")
        # A live measurement OWNS the fader: it drives camilla's main_volume
        # directly and never writes the persistence file, so the persisted level
        # says nothing about where the fader sits. A write of ANY size can
        # therefore land far above the run's level and take a driver above its
        # declared cap for the playing stimulus. Every level write is refused for
        # the life of the hold; MUTE stays open as the emergency door.
        # A SOURCE-OBSERVED write gets a 200 with `observation_applied: false`;
        # an AUTHORITATIVE one gets /measurement/hold's own 409 envelope.
        if measurement_hold.held():
            if not source_name:
                self._refuse_authoritative_write(kind="set", requested_pct=target_pct)
            else:
                with refusing_failure("declined observation state read"):
                    state = volume_ops.read_volume_state()
                if self._measurement_hold_decline(
                    source=str(source_name), requested_pct=target_pct,
                ) is not None:
                    return {**_volume_payload(state), "observation_applied": False}
        observation_applied: bool | None = None
        with refusing_failure("set volume"):
            if source_name:
                state, observation_applied = asyncio.run(
                    volume_ops.observe(
                        str(source_name),
                        target_pct,
                        initial=observation_initial,
                    ),
                )
            else:
                state = asyncio.run(volume_ops.set_level(target_pct))
        log_event(
            logger,
            "volume.set",
            new_pct=state.effective_percent,
            source=source_name or "authoritative",
            observation_applied=observation_applied,
            client=self.address_string(),
            # DEBUG for a declined observation: a slider drag of an inactive
            # source sends many of them, and nothing changed.
            level=(
                logging.DEBUG if observation_applied is False
                else logging.INFO
            ),
        )
        payload = _volume_payload(state)
        if observation_applied is not None:
            payload["observation_applied"] = observation_applied
        return payload

    @pair_action
    def _post_volume_mute(self) -> JsonAnswer:
        _refuse_unready_speaker()
        # An absent `muted` toggles: a mute, or a restore of the pre-mute level.
        # {"muted": true|false} sets the state idempotently.
        body = self._read_json()
        explicit = body.get("muted")
        if explicit is not None and not isinstance(explicit, bool):
            raise Refused("muted must be a boolean")
        # Unmuting restores the household level onto the fader the measurement is
        # holding, so it is a level write and is refused (see _post_volume_set).
        # Muting is the emergency door and stays open in both its shapes, explicit
        # and toggle-to-muted.
        if measurement_hold.held():
            resolves_unmuted = explicit is False
            if explicit is None:
                try:
                    state = volume_ops.read_volume_state()
                except Exception:  # noqa: BLE001
                    # An unreadable latch must not close the emergency door: the
                    # toggle proceeds as a MUTE, and toggle_mute's own read under
                    # the coordinator's lock decides the direction.
                    logger.exception("mute toggle state read failed")
                    resolves_unmuted = False
                else:
                    # The latch toggle_mute itself branches on, so the refusal
                    # cannot disagree with what the toggle would do.
                    resolves_unmuted = state.restore_percent is not None
            if resolves_unmuted:
                self._refuse_authoritative_write(kind="unmute", explicit=str(explicit))
        with refusing_failure("mute"):
            if explicit is None:
                state = asyncio.run(volume_ops.toggle_mute())
            else:
                state = asyncio.run(volume_ops.set_muted(explicit))
        log_event(
            logger,
            "volume.mute",
            new_pct=state.effective_percent,
            explicit=str(explicit),
            client=self.address_string(),
        )
        return _volume_payload(state)

    @pair_action
    def _post_transport(self) -> JsonAnswer:
        # A bonded follower's own renderers are parked: the leader owns playback.
        action = self.path.rsplit("/", 1)[1]  # toggle | next | previous
        with refusing_failure(f"transport {action}"):
            result = asyncio.run(_dispatch_transport(action))
        log_event(
            logger,
            "transport.dispatch",
            action=action,
            client=self.address_string(),
        )
        return result, 502 if "error" in result else 200

    @pair_action
    def _post_source_select(self) -> JsonAnswer:
        # Body: {"source": "airplay"} or {"source": "auto"}. The mux validates
        # policy and forwards the low-level lane choice to fan-in.
        body = self._read_json()
        source = str(body.get("source") or "").strip().lower()
        if source == "auto":
            cmd = wire.MUX_AUTO
        elif source in SOURCE_SELECT_IDS:
            cmd = wire.mux_select(source)
        else:
            choices = ", ".join(sorted(SOURCE_SELECT_IDS))
            raise Refused(f"source must be {choices}, or auto")
        result = _mux_command(cmd, timeout=6.0, label="source select")
        log_event(
            logger,
            "source.select",
            source=source,
            client=self.address_string(),
        )
        return result
